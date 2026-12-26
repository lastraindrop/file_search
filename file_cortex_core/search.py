#!/usr/bin/env python3
"""Search module for FileCortex.

Provides multi-mode file search with background threading support.
"""

import atexit
import contextlib
import os
import pathlib
import queue
import re
import sys
import threading
from collections.abc import Generator
from concurrent.futures import (
    FIRST_COMPLETED,
    CancelledError,
    Future,
    ThreadPoolExecutor,
    wait,
)
from typing import Any, Final

from pydantic import BaseModel, Field

from .config import logger
from .file_io import FileUtils

# Constants
MAX_SEARCH_RESULTS: Final = 5000
DEFAULT_BATCH_SIZE: Final = 40
DEFAULT_MAX_SIZE_MB: Final = 5

# Shared resource for parallel content search.
# NOTE: deliberately *not* ``Final`` -- the search loop may reinitialize this
# pool at runtime if it gets shut down out from under us (see
# ``_submit_content_task`` / ``_reinit_shared_pool``).
SHARED_SEARCH_POOL: ThreadPoolExecutor = ThreadPoolExecutor(max_workers=os.cpu_count() or 4)
_SEARCH_POOL_LOCK = threading.Lock()


def _register_pool_atexit(pool: ThreadPoolExecutor) -> None:
    """Registers an atexit hook that shuts ``pool`` down once.

    ``atexit.register`` cannot be undone, so each reinitialized pool would
    otherwise accumulate one more hook. The wrapper is idempotent per-pool
    and skips pools that are already gone, which keeps the hook count stable
    in the common case (no reinit) and bounded across reinits.
    """
    def _shutdown() -> None:
        with contextlib.suppress(Exception):
            pool.shutdown(
                wait=False,
                **({"cancel_futures": True} if sys.version_info >= (3, 9) else {}),
            )

    atexit.register(_shutdown)


_register_pool_atexit(SHARED_SEARCH_POOL)


def _reinit_shared_pool() -> ThreadPoolExecutor:
    """Recreate the shared content-search pool after an unexpected shutdown.

    Returns the freshly constructed executor and re-registers an ``atexit``
    hook so the new pool is still torn down at interpreter exit. Used by
    ``_submit_content_task`` as the recovery path when ``submit`` raises
    ``RuntimeError`` (the only public, version-stable signal that a
    ``ThreadPoolExecutor`` is no longer usable).
    """
    global SHARED_SEARCH_POOL
    with _SEARCH_POOL_LOCK:
        try:
            SHARED_SEARCH_POOL.shutdown(wait=False)
        except Exception:
            logger.exception("Failed to shut down stale search pool during reinit.")
        new_pool = ThreadPoolExecutor(max_workers=os.cpu_count() or 4)
        SHARED_SEARCH_POOL = new_pool
        _register_pool_atexit(new_pool)
        return new_pool


def _submit_content_task(func: Any, *args: Any) -> Future | None:
    """Submit ``func`` to the shared pool, robust against pool shutdown.

    Replaces the previous ``SHARED_SEARCH_POOL._shutdown`` guard, which relied
    on a private CPython implementation detail and is brittle across versions.
    Submission is wrapped in ``try/except RuntimeError``; on the first failure
    we reinitialize the pool once (covers the case where the pool was shut down
    mid-run) and retry. A second failure gives up gracefully.

    Returns the submitted Future, or ``None`` if the pool could not be used.
    """
    try:
        return SHARED_SEARCH_POOL.submit(func, *args)
    except RuntimeError:
        logger.warning("Shared search pool unavailable; attempting reinitialize.")
        _reinit_shared_pool()
        try:
            return SHARED_SEARCH_POOL.submit(func, *args)
        except RuntimeError:
            logger.warning(
                "Search pool still unusable after reinit; aborting content task."
            )
            return None


class SearchQuery(BaseModel):
    """Container for search parameters."""
    text: str = ""
    mode: str = "smart"  # smart, exact, regex (path), content (literal)
    manual_excludes: str = ""
    include_dirs: bool = False
    use_gitignore: bool = True
    is_inverse: bool = False
    case_sensitive: bool = False
    max_results: int = Field(default=MAX_SEARCH_RESULTS, ge=1, le=MAX_SEARCH_RESULTS)
    # 0 is a legitimate "read nothing" limit used to skip large-file reads.
    max_size_mb: int = Field(default=DEFAULT_MAX_SIZE_MB, ge=0, le=4096)
    positive_tags: list[str] = Field(default_factory=list)
    negative_tags: list[str] = Field(default_factory=list)


class PathMatcher:
    """Handles filename and path-based matching logic."""

    def __init__(self, query: SearchQuery):
        """Initializes the PathMatcher with the given search query."""
        self.query = query
        self.flags = 0 if query.case_sensitive else re.IGNORECASE

        # Pre-process keywords
        processed_text = query.text.strip() if query.case_sensitive else query.text.lower().strip()
        self.all_pos = query.positive_tags.copy()
        if (
            query.mode == "smart"
            and processed_text
            and processed_text not in (".", "..")
        ):
            for kw in processed_text.split():
                if kw not in self.all_pos:
                    self.all_pos.append(kw)

        self.neg_keywords = [k if query.case_sensitive else k.lower() for k in query.negative_tags]

        self.plain_pos: list[str] = []
        self.regex_pos: list[re.Pattern] = []

        for tag in self.all_pos:
            if tag.startswith("/") and tag.endswith("/") and len(tag) > 2:
                try:
                    self.regex_pos.append(re.compile(tag[1:-1], self.flags))
                    continue
                except re.error:
                    pass
            self.plain_pos.append(tag if query.case_sensitive else tag.lower())

        self.main_re: re.Pattern | None = None
        if query.mode not in ("smart", "exact", "regex", "content"):
            raise ValueError(f"Unknown search mode: {query.mode}")
        if query.mode == "regex" and query.text.strip():
            try:
                self.main_re = re.compile(query.text, self.flags)
            except (re.error, OverflowError) as exc:
                raise ValueError(f"Invalid regex: {exc}") from exc

    def matches(self, name: str, rel_path: pathlib.Path | None = None) -> bool:
        """Determines if a name/path matches the criteria."""
        if not (self.query.text or self.all_pos or self.neg_keywords) or (
            self.query.mode != "regex" and self.query.text.strip() in (".", "..")
            and not (self.all_pos or self.neg_keywords)
        ):
            found = False
        else:
            target_path = str(rel_path).replace("\\", "/") if rel_path else name
            if not self.query.case_sensitive:
                target_path = target_path.lower()

            found = False
            tags_match = self.matches_tags(target_path)
            if self.query.mode == "smart":
                found = tags_match
            elif self.query.mode == "exact":
                text = self.query.text
                target_text = text if self.query.case_sensitive else text.lower()
                found = ((target_text in target_path) if target_text else True) and tags_match
            elif self.query.mode == "regex":
                if self.main_re:
                    found = self.main_re.search(target_path) is not None and tags_match
                else:
                    found = tags_match
            elif self.query.mode == "content":
                found = tags_match

        return found != self.query.is_inverse

    def matches_tags(self, target_path: str) -> bool:
        """Applies positive and negative path tags consistently across modes."""
        has_plain = all(keyword in target_path for keyword in self.plain_pos)
        has_regex = all(regex.search(target_path) for regex in self.regex_pos)
        has_negative = any(keyword in target_path for keyword in self.neg_keywords)
        return has_plain and has_regex and not has_negative


class ContentMatcher:
    """Handles file content-based matching logic."""

    def __init__(self, query: SearchQuery, path_matcher: PathMatcher):
        """Initializes the ContentMatcher with query and path matcher."""
        self.query = query
        self.path_matcher = path_matcher

    def match_file(
        self, path: pathlib.Path, rel_path: pathlib.Path | None = None
    ) -> tuple[bool, str]:
        """Scans file content for matches."""
        if self.query.mode != "content" or not self.query.text.strip():
            return False, ""

        try:
            limit = self.query.max_size_mb * 1024 * 1024
            if limit <= 0 or path.stat().st_size > limit:
                return False, ""

            target_rel = rel_path if rel_path is not None else path
            path_value = str(target_rel).replace("\\", "/")
            if not self.query.case_sensitive:
                path_value = path_value.lower()
            if not self.path_matcher.matches_tags(path_value):
                # Inverting a failed path predicate requires no content access.
                # Never expose a snippet from a tag-excluded file.
                if not self.query.is_inverse or not path.is_file():
                    return False, ""
                with path.open("rb"):
                    return True, ""

            content = FileUtils.read_text_smart(path, max_bytes=limit, require_complete=True)
            found = False
            snippet = ""

            target_query = self.query.text if self.query.case_sensitive else self.query.text.lower()

            for line in content.splitlines():
                target_line = line if self.query.case_sensitive else line.lower()

                offset = target_line.find(target_query)
                if offset >= 0:
                    found = True
                    start = max(0, min(offset - 128, len(line) - 512))
                    snippet = line[start:start + 512].strip()
                    break

            return found != self.query.is_inverse, snippet
        except Exception:
            logger.exception(f"Content search error in {path}")
            return False, ""


def search_generator(
    root_dir: pathlib.Path,
    search_text: str,
    search_mode: str,
    manual_excludes: str,
    include_dirs: bool = False,
    use_gitignore: bool = True,
    is_inverse: bool = False,
    case_sensitive: bool = False,
    max_results: int = MAX_SEARCH_RESULTS,
    max_size_mb: int = DEFAULT_MAX_SIZE_MB,
    stop_event: threading.Event | None = None,
    positive_tags: list[str] | None = None,
    negative_tags: list[str] | None = None,
    strict_errors: bool = False,
) -> Generator[dict[str, Any], None, None]:
    """Orchestrates the multi-mode search process.

    Args:
        root_dir: Directory to search.
        search_text: Query string.
        search_mode: smart, exact, regex (relative paths) or content (literal lines).
        manual_excludes: Glob patterns to skip.
        include_dirs: Whether to return directory matches.
        use_gitignore: Respect .gitignore files.
        is_inverse: Flip match results.
        case_sensitive: Case sensitivity flag.
        max_results: Cap on result count.
        max_size_mb: Memory limit for content search.
        stop_event: External cancellation signal.
        positive_tags: List of required tags.
        negative_tags: List of forbidden tags.
        strict_errors: Raise ValueError for invalid modes or regular expressions.

    Yields:
        Metadata dictionaries for each match.
    """
    query = SearchQuery(
        text=search_text,
        mode=search_mode,
        manual_excludes=manual_excludes,
        include_dirs=include_dirs,
        use_gitignore=use_gitignore,
        is_inverse=is_inverse,
        case_sensitive=case_sensitive,
        max_results=max_results,
        max_size_mb=max_size_mb,
        positive_tags=positive_tags or [],
        negative_tags=negative_tags or [],
    )

    # Content search needs actual text: without it a full-tree walk would
    # read every file for nothing. Tag-only filtering still works in path
    # modes, but there is no content to match here.
    if query.mode == "content" and not query.text.strip():
        return

    try:
        path_matcher = PathMatcher(query)
    except ValueError as exc:
        if strict_errors:
            raise
        # Legacy library callers expect an empty iterator on invalid input.
        logger.warning("%s", exc)
        return
    root_path = pathlib.Path(root_dir)
    # Patterns are matched with fnmatch, which is already case-insensitive on
    # Windows; on POSIX lowercasing them would break patterns that include
    # uppercase characters (e.g. ".DS_Store").
    excludes = [e.strip() for e in query.manual_excludes.split() if e.strip()]
    git_spec = FileUtils.get_gitignore_spec(root_path) if query.use_gitignore else None

    content_matcher = ContentMatcher(query, path_matcher)

    count = 0
    content_futures: dict[Future, dict[str, Any]] = {}

    try:
        for full_path, rel_path in FileUtils.walk_filtered(
            root_path, excludes, git_spec,
            include_dirs=query.include_dirs,
            stop_event=stop_event,
        ):
            if stop_event and stop_event.is_set():
                break

            is_dir = full_path.is_dir()

            if is_dir:
                if path_matcher.matches(full_path.name, rel_path):
                    count += 1
                    meta = FileUtils.get_metadata(full_path)
                    yield {"match_type": "📁 Folder", **meta}
                    if count >= query.max_results:
                        break
                continue

            try:
                meta = FileUtils.get_metadata(full_path)
            except Exception:
                continue

            if query.mode in ("smart", "exact", "regex"):
                if path_matcher.matches(full_path.name, rel_path):
                    count += 1
                    yield {
                        "match_type": "Inverse Match" if query.is_inverse else "Match",
                        **meta,
                    }
                if count >= query.max_results:
                    break
            elif query.mode == "content" and query.text:
                rel_path_str = str(rel_path).replace("\\", "/")
                if not query.case_sensitive:
                    rel_path_str = rel_path_str.lower()
                # Pre-filter using tags against relative path before disk reading
                if not query.is_inverse and not path_matcher.matches_tags(rel_path_str):
                    continue

                # Robust submission: avoid the private ``_shutdown`` attribute
                # (a CPython implementation detail). ``_submit_content_task``
                # catches ``RuntimeError`` from ``submit`` -- the public signal
                # that the pool is shut down (e.g. atexit fired during
                # interpreter teardown) -- and reinitializes the pool once.
                future = _submit_content_task(content_matcher.match_file, full_path, rel_path)
                if future is None:
                    break
                content_futures[future] = meta

                if len(content_futures) >= DEFAULT_BATCH_SIZE:
                    done_batch = [f for f in content_futures if f.done()]
                    while not done_batch and content_futures:
                        # Backpressure: do not submit an unbounded number of
                        # disk reads when the executor cannot keep up. Wait
                        # in short slices so stop_event stays responsive
                        # (a bare next(as_completed(...)) would block
                        # indefinitely and delay cancellation by seconds).
                        _done, _pending = wait(
                            content_futures,
                            timeout=0.1,
                            return_when=FIRST_COMPLETED,
                        )
                        done_batch = list(_done)
                        if stop_event and stop_event.is_set():
                            done_batch = []
                            break

                    for f in done_batch:
                        try:
                            is_match, snippet = f.result()
                        except (CancelledError, Exception):
                            # Includes CancelledError (BaseException on
                            # Python 3.8+): the shared pool can be
                            # reinitialized by a concurrent search, which
                            # cancels in-flight tasks. Without this handler
                            # the exception would kill the generator and
                            # leave the UI waiting for DONE forever.
                            content_futures.pop(f, None)
                            continue
                        info = content_futures.pop(f)
                        if is_match:
                            count += 1
                            yield {
                                "match_type": "Inverse Match" if is_inverse else "Content Match",
                                "snippet": snippet,
                                **info,
                            }
                            if count >= query.max_results:
                                break
                if count >= query.max_results:
                    break

        if stop_event and stop_event.is_set():
            return

        # Final drain of remaining content futures.
        #
        # NOTE: neither as_completed() nor wait() reports futures in the
        # CANCELLED state (as opposed to CANCELLED_AND_NOTIFIED) — a future
        # cancelled by a concurrent pool reinit BEFORE the wait starts would
        # block as_completed() forever. Harvest done() futures explicitly
        # first, then bounded-wait for the rest; CancelledError escaping
        # f.result() (BaseException on 3.8+) is caught so the generator can
        # always reach its DONE sentinel.
        while content_futures:
            if count >= query.max_results:
                break
            batch = [f for f in content_futures if f.done()]
            if not batch:
                _done, _pending = wait(
                    content_futures,
                    timeout=0.2,
                    return_when=FIRST_COMPLETED,
                )
                batch = list(_done)
                if not batch:
                    if stop_event and stop_event.is_set():
                        break
                    continue
            for f in batch:
                try:
                    is_match, snippet = f.result()
                    info = content_futures.pop(f, None)
                except (Exception, CancelledError):
                    content_futures.pop(f, None)
                    continue
                if is_match and info is not None:
                    count += 1
                    yield {
                        "match_type": "Inverse Match" if is_inverse else "Content Match",
                        "snippet": snippet,
                        **info,
                    }
                    if count >= query.max_results:
                        break

    finally:
        # Cancel any pending content search tasks
        for f in content_futures:
            if not f.done():
                f.cancel()
        content_futures.clear()


class SearchWorker(threading.Thread):
    """Background search runner for UI integration."""

    def __init__(
        self,
        root_dir: pathlib.Path,
        search_text: str,
        search_mode: str,
        manual_excludes: str,
        include_dirs: bool,
        result_queue: queue.Queue,
        stop_event: threading.Event,
        use_gitignore: bool = True,
        is_inverse: bool = False,
        case_sensitive: bool = False,
        max_results: int = MAX_SEARCH_RESULTS,
        max_size_mb: int = DEFAULT_MAX_SIZE_MB,
        positive_tags: list[str] | None = None,
        negative_tags: list[str] | None = None,
    ) -> None:
        """Initializes the background worker."""
        super().__init__(daemon=True)
        self.root_dir = root_dir
        self.search_text = search_text
        self.search_mode = search_mode
        self.manual_excludes = manual_excludes
        self.include_dirs = include_dirs
        self.result_queue = result_queue
        self.stop_event = stop_event
        self.use_gitignore = use_gitignore
        self.is_inverse = is_inverse
        self.case_sensitive = case_sensitive
        self.max_results = max_results
        self.max_size_mb = max_size_mb
        self.positive_tags = positive_tags
        self.negative_tags = negative_tags

    def run(self) -> None:
        """Executes the search and feeds the result queue."""
        gen = search_generator(
            self.root_dir,
            self.search_text,
            self.search_mode,
            self.manual_excludes,
            self.include_dirs,
            self.use_gitignore,
            self.is_inverse,
            self.case_sensitive,
            self.max_results,
            max_size_mb=self.max_size_mb,
            stop_event=self.stop_event,
            positive_tags=self.positive_tags,
            negative_tags=self.negative_tags,
            strict_errors=True,
        )
        try:
            for result in gen:
                if self.stop_event.is_set():
                    break
                self.result_queue.put(result)
        except (Exception, CancelledError) as e:
            # BUG-C6 fix: push error to queue so UI knows the worker died.
            # CancelledError (BaseException on 3.8+) must be listed
            # explicitly or it would escape and skip the DONE sentinel.
            logger.exception("SearchWorker thread crashed")
            self.result_queue.put(("ERROR", str(e)))
        finally:
            gen.close()
        self.result_queue.put(("DONE", "DONE"))
