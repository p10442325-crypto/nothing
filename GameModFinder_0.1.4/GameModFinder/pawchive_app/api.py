from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, local
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlparse
from urllib.request import Request, urlopen

from .models import Creator, Post

DEFAULT_API = "https://pawchive.pw/api/v1"
APP_USER_AGENT = "PawchiveModFinder/1.0 (+https://github.com/p10442325-crypto/nothing)"
MAX_CREATOR_POST_PAGES = 120
_REQUEST_LOCK = Lock()
_LAST_REQUEST_AT = 0.0


class PawchiveError(RuntimeError):
    pass


class PawchiveClient:
    """Public API client with a real-browser fallback for Windows TLS resets.

    Normal API calls do not carry Pawchive account cookies. If Python's TLS
    connection is reset by the remote host, retry the same public URL through
    the locally installed Chrome or Edge browser via Playwright.
    """

    def __init__(self, api_base: str = DEFAULT_API, timeout: int = 25,
                 min_interval: float = 1.0, user_agent: str = APP_USER_AGENT) -> None:
        self.api_base = api_base.rstrip("/")
        self.timeout = max(5, int(timeout))
        self.min_interval = max(1.0, float(min_interval))
        self.user_agent = user_agent
        self.last_detail_failures = 0
        self.last_creator_raw_count: int | None = None
        self.last_creator_parse_failures = 0
        self._playwright = None
        self._browser = None
        self._context = None
        self._page = None
        self._browser_channel = ""

    def close(self) -> None:
        """Release only the temporary browser session created by this client."""
        for resource in (self._context, self._browser):
            if resource is not None:
                try:
                    resource.close()
                except Exception:
                    pass
        self._context = self._browser = self._page = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception:
                pass
        self._playwright = None

    def __enter__(self) -> "PawchiveClient":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    def _wait_for_request_slot(self) -> None:
        global _LAST_REQUEST_AT
        with _REQUEST_LOCK:
            remaining = self.min_interval - (time.monotonic() - _LAST_REQUEST_AT)
            if remaining > 0:
                time.sleep(remaining)
            _LAST_REQUEST_AT = time.monotonic()

    def _browser_get_text(self, url: str) -> str:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise PawchiveError(
                "Python 연결이 차단됐고 선택 브라우저 전송 패키지가 없습니다. "
                "선택 기능 설치: .venv\\Scripts\\python.exe -m pip install -r requirements-optional.txt"
            ) from exc

        if self._page is None:
            self._playwright = sync_playwright().start()
            launch_errors: list[str] = []
            for channel in ("chrome", "msedge"):
                try:
                    self._browser = self._playwright.chromium.launch(
                        channel=channel,
                        headless=True,
                    )
                    self._browser_channel = channel
                    break
                except Exception as exc:
                    launch_errors.append(f"{channel}: {exc}")
            if self._browser is None:
                self._playwright.stop()
                self._playwright = None
                raise PawchiveError(
                    "Python 연결이 끊겨 Chrome/Edge로 재시도했지만 브라우저를 실행하지 못했습니다. "
                    "Google Chrome 또는 Microsoft Edge를 설치해 주세요. "
                    + " | ".join(launch_errors[-2:])
                )
            self._context = self._browser.new_context(
                locale="ko-KR",
                user_agent=self.user_agent,
                ignore_https_errors=False,
            )
            self._page = self._context.new_page()
            self._page.set_default_navigation_timeout(self.timeout * 1000)

        try:
            response = self._page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=self.timeout * 1000,
            )
            if response is None:
                raise PawchiveError("Chrome/Edge에서 Pawchive HTTP 응답을 받지 못했습니다.")
            if response.status == 404:
                raise PawchiveError("Pawchive API 경로를 찾지 못했습니다 (HTTP 404).")
            if response.status == 429:
                raise PawchiveError("Pawchive 요청 제한(429)에 도달했습니다. 잠시 후 다시 시도해 주세요.")
            if response.status >= 400:
                raise PawchiveError(f"Chrome/Edge Pawchive API 오류: HTTP {response.status}")
            return response.text()
        except PawchiveError:
            raise
        except Exception as exc:
            raise PawchiveError(
                f"Chrome/Edge에서도 Pawchive 연결이 실패했습니다: {exc}"
            ) from exc

    def _decode_json(self, body: str) -> Any:
        try:
            return json.loads(body)
        except (TypeError, ValueError) as exc:
            preview = (body or "").strip().replace("\\r", " ").replace("\\n", " ")[:180]
            raise PawchiveError(
                "Pawchive가 JSON이 아닌 응답을 반환했습니다. "
                f"응답 일부: {preview or '(내용 없음)'}"
            ) from exc

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        self._wait_for_request_slot()
        url = (
            path if path.startswith(("https://", "http://"))
            else self.api_base + "/" + path.lstrip("/")
        )
        if params:
            clean = {key: value for key, value in params.items() if value is not None}
            if clean:
                url += "?" + urlencode(clean)
        request = Request(
            url,
            headers={"Accept": "application/json", "User-Agent": self.user_agent},
            method="GET",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8")
            return self._decode_json(body)
        except HTTPError as exc:
            if exc.code == 404:
                raise PawchiveError(f"Pawchive API 경로를 찾지 못했습니다 (HTTP 404): {path}") from exc
            if exc.code == 429:
                raise PawchiveError("Pawchive 요청 제한(429)에 도달했습니다. 잠시 후 다시 시도해 주세요.") from exc
            if exc.code not in (403, 500, 502, 503, 520, 521, 522, 524):
                raise PawchiveError(f"Pawchive API 오류: HTTP {exc.code}") from exc
            python_error: Exception = exc
        except (URLError, TimeoutError, OSError) as exc:
            python_error = exc

        # Some Windows networks reset Python's TLS socket while the installed
        # browser can still load the same HTTPS endpoint. Retry without cookies.
        try:
            return self._decode_json(self._browser_get_text(url))
        except PawchiveError as browser_error:
            raise PawchiveError(
                "Pawchive 연결에 실패했습니다. "
                f"Python 연결: {python_error}. 브라우저 재시도: {browser_error}"
            ) from browser_error

    @staticmethod
    def _list_payload_with_count(
        payload: Any, label: str
    ) -> tuple[list[dict[str, Any]], int]:
        """Normalize list responses while retaining the server's raw item count."""
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)], len(payload)

        if isinstance(payload, dict):
            # Pawchive clients in the wild have observed both flat and nested
            # wrappers. Prefer known collection keys before a generic fallback.
            for key in ("posts", "creators", "results", "data", "items"):
                value = payload.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)], len(value)
                if isinstance(value, dict):
                    for nested_key in ("posts", "results", "items", "data"):
                        nested = value.get(nested_key)
                        if isinstance(nested, list):
                            return [item for item in nested if isinstance(item, dict)], len(nested)

            # Some API versions wrap the list under a renamed collection key.
            for key, value in payload.items():
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)], len(value)

        raise PawchiveError(f"{label} 응답 형식이 예상과 다릅니다.")

    @staticmethod
    def _list_payload(payload: Any, label: str) -> list[dict[str, Any]]:
        return PawchiveClient._list_payload_with_count(payload, label)[0]

    def list_creators(self) -> list[Creator]:
        raw = self._list_payload(self._get_json("/creators"), "크리에이터 목록")
        result: list[Creator] = []
        for item in raw:
            try:
                result.append(Creator.from_api(item))
            except ValueError:
                continue
        return result

    def resolve_creator(self, service: str, creator_id: str) -> Creator:
        service, creator_id = service.strip(), creator_id.strip()
        if not service or not creator_id:
            raise ValueError("서비스와 크리에이터 ID를 모두 입력해 주세요.")
        path = f"/{quote(service, safe='')}/user/{quote(creator_id, safe='')}/profile"
        payload = self._get_json(path)
        if isinstance(payload, dict):
            candidate = payload.get("creator") if isinstance(payload.get("creator"), dict) else payload
            try:
                return Creator.from_api(candidate)
            except ValueError:
                pass
        for creator in self.list_creators():
            if creator.service.casefold() == service.casefold() and creator.creator_id == creator_id:
                return creator
        raise PawchiveError("크리에이터를 찾지 못했습니다. 서비스와 ID를 확인해 주세요.")

    def search_creators(self, query: str = "", service: str | None = None,
                        creator_id: str | None = None) -> list[Creator]:
        needle = query.casefold().strip()
        return [
            creator for creator in self.list_creators()
            if (not service or creator.service.casefold() == service.casefold())
            and (not creator_id or creator.creator_id == creator_id)
            and (not needle or needle in creator.name.casefold()
                 or needle in creator.creator_id.casefold())
        ]

    def creator_tags(self, service: str, creator_id: str) -> list[str]:
        """Return the Pawchive tags registered for one creator."""
        path = f"/{quote(service, safe='')}/user/{quote(creator_id, safe='')}/tags"
        payload = self._get_json(path)
        if isinstance(payload, dict):
            for key in ("tags", "results", "data", "items"):
                candidate = payload.get(key)
                if isinstance(candidate, list):
                    payload = candidate
                    break
                if isinstance(candidate, dict):
                    payload = [{"tag": name} for name in candidate]
                    break
            else:
                if any(key in payload for key in ("tag", "name", "label", "value")):
                    payload = [payload]
                else:
                    payload = [{"tag": key} for key in payload]

        if not isinstance(payload, list):
            return []

        result: list[str] = []
        seen: set[str] = set()
        for item in payload:
            if isinstance(item, str):
                value = item
            elif isinstance(item, dict):
                value = (
                    item.get("tag") or item.get("name") or item.get("label")
                    or item.get("value") or item.get("id") or ""
                )
                if isinstance(value, dict):
                    value = value.get("name") or value.get("tag") or ""
            else:
                continue
            tag = str(value).strip()
            key = tag.casefold()
            if tag and key not in seen:
                seen.add(key)
                result.append(tag)
        return sorted(result, key=str.casefold)

    def _creator_posts_endpoints(
        self, service: str, creator_id: str, offset: int,
        query: str | None = None, tag: str | None = None,
    ) -> list[str]:
        """Build compatible creator-list routes used by current Pawchive clients."""
        parsed = urlparse(self.api_base)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        api_path = parsed.path.rstrip("/")
        if api_path.endswith("/api/v1"):
            site_root = origin + api_path[:-len("/api/v1")]
        else:
            site_root = origin

        creator_path = (
            f"/{quote(service, safe='')}/user/{quote(creator_id, safe='')}"
        )
        fields = (
            "id,user,service,title,shared_file,added,published,edited,"
            "file,attachments,tags,content"
        )
        common = {key: value for key, value in (("q", query), ("tag", tag)) if value is not None}
        candidates = [
            (f"{site_root}/api/v1{creator_path}/posts", {**common, "o": offset, "fields": fields}),
            (f"{site_root}/api/v1{creator_path}/posts", {**common, "o": offset}),
            (f"{site_root}/api/v1{creator_path}", {**common, "o": offset}),
            (f"{site_root}/api{creator_path}", {**common, "o": offset}),
            (f"{site_root}/api/v1{creator_path}", {**common, "offset": offset, "limit": 50}),
        ]
        return [
            url + ("?" + urlencode(params) if params else "")
            for url, params in candidates
        ]

    def _fetch_creator_posts_page(
        self, service: str, creator_id: str, offset: int = 0,
        query: str | None = None, tag: str | None = None,
        known_post_keys: set[str] | None = None,
        stop_on_known: bool = False,
    ) -> tuple[list[Post], int]:
        if offset < 0 or offset % 50:
            raise ValueError("Pawchive offset은 0 이상의 50 단위여야 합니다.")

        known = known_post_keys or set()
        errors: list[str] = []
        empty_fallback: tuple[list[Post], int, int] | None = None
        repeated_fallback: tuple[list[Post], int, int] | None = None

        # A route can return HTTP 200 with a list but silently ignore the
        # offset. Do not accept a page containing only IDs already loaded.
        # Try the remaining compatible routes before deciding it is repeated.
        for url in self._creator_posts_endpoints(service, creator_id, offset, query, tag):
            try:
                payload = self._get_json(url)
                payload_items, raw_count = self._list_payload_with_count(
                    payload, "크리에이터 게시물 목록"
                )
            except PawchiveError as exc:
                if "429" in str(exc):
                    raise
                errors.append(f"{url}: {exc}")
                continue

            creator = Creator(service=service, creator_id=creator_id)
            parsed: list[Post] = []
            parse_failures = 0
            for item in payload_items:
                try:
                    parsed.append(Post.from_api(item, creator))
                except ValueError:
                    parse_failures += 1

            if raw_count == 0:
                if empty_fallback is None:
                    empty_fallback = ([], 0, parse_failures)
                # An empty 200 response can come from an outdated alias.
                # Try the other routes in case one of them is still live.
                continue

            if not parsed:
                errors.append(
                    f"{url}: 원본 {raw_count}개 중 파싱 가능한 게시물이 없습니다."
                )
                continue

            has_new_posts = any(post.key not in known for post in parsed)
            if offset > 0 and known and not has_new_posts:
                repeated_fallback = (parsed, raw_count, parse_failures)
                if stop_on_known:
                    self.last_creator_raw_count = raw_count
                    self.last_creator_parse_failures = parse_failures
                    return parsed, raw_count
                errors.append(f"{url}: 이전 페이지와 동일한 게시물 묶음이 반환됐습니다.")
                continue

            self.last_creator_raw_count = raw_count
            self.last_creator_parse_failures = parse_failures
            return parsed, raw_count

        # No endpoint produced a new page. Return the duplicate page so the
        # caller can identify the lack of progress and stop without looping.
        if repeated_fallback is not None:
            posts, raw_count, parse_failures = repeated_fallback
            self.last_creator_raw_count = raw_count
            self.last_creator_parse_failures = parse_failures
            return posts, raw_count

        if empty_fallback is not None:
            _posts, raw_count, parse_failures = empty_fallback
            self.last_creator_raw_count = raw_count
            self.last_creator_parse_failures = parse_failures
            return [], raw_count

        detail = " | ".join(errors[-5:])
        raise PawchiveError(
            "크리에이터 게시물 목록을 가져오지 못했습니다. "
            f"지원하는 API 경로를 모두 시도했습니다. {detail}"
        )

    def creator_posts(self, service: str, creator_id: str, offset: int = 0,
                      query: str | None = None, tag: str | None = None,
                      known_post_keys: set[str] | None = None,
                      stop_on_known: bool = False) -> list[Post]:
        posts, _raw_count = self._fetch_creator_posts_page(
            service, creator_id, offset=offset, query=query, tag=tag,
            known_post_keys=known_post_keys, stop_on_known=stop_on_known,
        )
        return posts

    def all_creator_posts(
        self, service: str, creator_id: str, query: str | None = None,
        max_pages: int | None = None, tag: str | None = None,
        progress: Callable[[str], None] | None = None,
        known_post_keys: set[str] | None = None,
        initial_max_pages: int = 5,
    ) -> list[Post]:
        """Fetch new creator posts until the previously stored timeline is reached.

        A first import is deliberately bounded to the newest configured pages.
        Later syncs walk newest-first and stop as soon as a page intersects the
        local database, avoiding a full historical re-download.
        Explicit max_pages keeps the ability to request a bounded or full scan.
        """
        result: list[Post] = []
        stored_keys = set(known_post_keys or ())
        seen_keys = set(stored_keys)
        offset = 0
        pages = 0
        if max_pages is not None:
            page_limit = max(0, min(int(max_pages), MAX_CREATOR_POST_PAGES))
        elif stored_keys:
            page_limit = MAX_CREATOR_POST_PAGES
        else:
            page_limit = max(1, min(int(initial_max_pages), MAX_CREATOR_POST_PAGES))
        last_raw_count = 0

        while pages < page_limit:
            self.last_creator_raw_count = None
            page = self.creator_posts(
                service, creator_id, offset=offset, query=query, tag=tag,
                known_post_keys=seen_keys,
                stop_on_known=bool(stored_keys),
            )
            raw_count = (
                self.last_creator_raw_count
                if isinstance(self.last_creator_raw_count, int)
                else len(page)
            )
            last_raw_count = raw_count
            found_stored_post = any(post.key in stored_keys for post in page)
            new_posts = [post for post in page if post.key not in seen_keys]
            pages += 1

            if not new_posts:
                if progress:
                    reason = "기존 게시물 경계 도달" if found_stored_post else (
                        "중복 페이지 감지" if page else "더 이상 게시물이 없음"
                    )
                    progress(
                        f"게시물 동기화 종료 · {reason} · "
                        f"신규 {len(result):,}개 · {pages}페이지 확인"
                    )
                break

            result.extend(new_posts)
            seen_keys.update(post.key for post in new_posts)
            if progress:
                progress(
                    f"최신 게시물 확인 중 · 신규 {len(result):,}개 · "
                    f"{pages}/{page_limit}페이지 · offset {offset}"
                )

            # Include any new records on the boundary page, then stop. Older
            # records are already in the local database from a previous sync.
            if found_stored_post:
                if progress:
                    progress(
                        f"기존 게시물 경계 도달 · 신규 {len(result):,}개 반영"
                    )
                break
            if raw_count < 50:
                break
            offset += 50
        else:
            if progress:
                progress(
                    f"안전 페이지 한도({page_limit}) 도달 · "
                    f"신규 {len(result):,}개 확인"
                )

        if pages >= page_limit and page_limit > 0 and last_raw_count >= 50 and progress:
            progress(
                f"안전 페이지 한도({page_limit}) 도달 · "
                f"신규 {len(result):,}개 확인"
            )
        return result

    def recent_posts(self, query: str | None = None, offset: int = 0) -> list[Post]:
        if offset < 0 or offset % 50:
            raise ValueError("Pawchive offset은 0 이상의 50 단위여야 합니다.")
        raw = self._list_payload(
            self._get_json("/posts", {"q": query, "o": offset}),
            "게시물 탐색",
        )
        result: list[Post] = []
        for item in raw:
            try:
                result.append(Post.from_api(item))
            except ValueError:
                continue
        return result

    def all_recent_posts(self, query: str | None = None, max_pages: int | None = None) -> list[Post]:
        """Fetch every available 50-item page from the global feed."""
        result: list[Post] = []
        offset = 0
        pages = 0
        while max_pages is None or pages < max_pages:
            page = self.recent_posts(query=query, offset=offset)
            result.extend(page)
            pages += 1
            if len(page) < 50:
                break
            offset += 50
        return result

    def post_detail(self, service: str, creator_id: str, post_id: str) -> dict[str, Any]:
        """Fetch one complete post, accepting the response wrappers used by Pawchive."""
        path = (
            f"/{quote(service, safe='')}/user/{quote(creator_id, safe='')}"
            f"/post/{quote(post_id, safe='')}"
        )
        payload = self._get_json(path)
        candidates: list[dict[str, Any]] = []
        if isinstance(payload, list):
            candidates = [item for item in payload if isinstance(item, dict)]
        elif isinstance(payload, dict):
            for candidate in (
                payload.get("post"),
                (payload.get("data") or {}).get("post")
                if isinstance(payload.get("data"), dict) else None,
                payload.get("data"),
                payload,
            ):
                if isinstance(candidate, dict) and candidate not in candidates:
                    candidates.append(candidate)

        expected = str(post_id)
        for candidate in candidates:
            candidate_id = str(candidate.get("id") or candidate.get("post_id") or "")
            if candidate_id == expected:
                return candidate
        if len(candidates) == 1 and not (candidates[0].get("id") or candidates[0].get("post_id")):
            raise PawchiveError("게시물 상세 응답에 게시물 ID가 없습니다.")
        raise PawchiveError("게시물 상세 응답에서 요청한 게시물을 찾지 못했습니다.")

    def post_page_html(self, service: str, creator_id: str, post_id: str) -> str:
        """Fetch the rendered Pawchive post page for links omitted from its JSON API."""
        url = (
            f"https://pawchive.pw/{quote(service, safe='')}/user/"
            f"{quote(creator_id, safe='')}/post/{quote(post_id, safe='')}"
        )
        self._wait_for_request_slot()
        request = Request(
            url,
            headers={"Accept": "text/html,application/xhtml+xml", "User-Agent": self.user_agent},
            method="GET",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                return response.read().decode("utf-8", "replace")
        except HTTPError as exc:
            if exc.code == 404:
                raise PawchiveError("Pawchive 게시물 페이지를 찾지 못했습니다 (HTTP 404).") from exc
            if exc.code == 429:
                raise PawchiveError("Pawchive 요청 제한(429)에 도달했습니다. 잠시 후 다시 시도해 주세요.") from exc
            if exc.code not in (403, 500, 502, 503, 520, 521, 522, 524):
                raise PawchiveError(f"Pawchive 게시물 페이지 오류: HTTP {exc.code}") from exc
            python_error: Exception = exc
        except (URLError, TimeoutError, OSError) as exc:
            python_error = exc

        try:
            return self._browser_get_text(url)
        except PawchiveError as browser_error:
            raise PawchiveError(
                "Pawchive 게시물 페이지를 가져오지 못했습니다. "
                f"Python 연결: {python_error}. 브라우저 재시도: {browser_error}"
            ) from browser_error

    @staticmethod
    def _post_needs_detail(post: Post) -> bool:
        """Expand incomplete list records and deferred archives, not full posts.

        Pawchive list records can be partial even when they contain no filename
        yet. Use the API's completeness hints before deciding that a post has
        no archive; otherwise a page can report hundreds of fetched posts while
        the archive-only browser incorrectly shows zero.
        """
        raw = post.raw if isinstance(post.raw, dict) else {}
        if raw.get("detail_fetched") is False or raw.get("has_full") is False:
            return True
        if any(raw.get(flag) is True for flag in (
            "partial", "is_partial", "truncated", "is_truncated",
        )):
            return True
        if "substring" in raw and "content" not in raw:
            return True

        # Some list records expose a file count before all file references.
        supplied_files = len(post.files)
        for field_name in ("attachment_count", "attachments_count", "file_count"):
            value = raw.get(field_name)
            try:
                known_count = int(value)
            except (TypeError, ValueError):
                continue
            if known_count > supplied_files:
                return True

        suffixes = (
            ".zip", ".7z", ".rar", ".tar", ".gz", ".bz2", ".xz",
            ".tgz", ".tbz2", ".txz",
        )
        for attachment in post.files:
            name = unquote((attachment.name or "").strip()).casefold()
            is_archive = name.endswith(suffixes)
            if not attachment.path and (attachment.deferred or is_archive):
                return True
        return False

    def complete_post_metadata(
        self, posts: list[Post], *, max_workers: int = 2
    ) -> list[Post]:
        """Fill missing attachment metadata from each post's detail endpoint.

        Keep list order and preserve the list response if an individual detail
        request fails, so one incomplete record cannot discard an entire page.
        """
        pending = [post for post in posts if self._post_needs_detail(post)]
        self.last_detail_failures = 0
        if not pending:
            return posts

        worker_state = local()
        clients: list[PawchiveClient] = []
        clients_lock = Lock()

        def complete(post: Post) -> Post:
            client = getattr(worker_state, "client", None)
            if client is None:
                client = PawchiveClient(
                    api_base=self.api_base,
                    timeout=self.timeout,
                    min_interval=self.min_interval,
                    user_agent=self.user_agent,
                )
                worker_state.client = client
                with clients_lock:
                    clients.append(client)
            try:
                detail = client.post_detail(post.service, post.creator_id, post.post_id)
                merged = dict(post.raw)
                merged.update(detail)
                merged.setdefault("id", post.post_id)
                merged.setdefault("service", post.service)
                merged.setdefault("user", post.creator_id)
                return Post.from_api(
                    merged,
                    Creator(service=post.service, creator_id=post.creator_id),
                )
            except Exception:
                with clients_lock:
                    self.last_detail_failures += 1
                return post

        try:
            with ThreadPoolExecutor(max_workers=max(1, min(int(max_workers), 2))) as pool:
                replacements = list(pool.map(complete, pending))
        finally:
            for client in clients:
                client.close()

        by_key = {post.key: post for post in replacements}
        return [by_key.get(post.key, post) for post in posts]
