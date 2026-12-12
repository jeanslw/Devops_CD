"""镜像制品库服务 - 数据库缓存 + 定时同步 + CRUD"""

import logging
import threading
import urllib.parse
from datetime import datetime, timezone

from backend.config import settings
from backend.database import Database
from backend.services.ci_client import CiClientError, get_ci_client
from backend.services.registry_provider import (
    HarborUnavailableError,
    RegistryPermissionDeniedError,
    get_registry_provider,
    registry_capabilities,
    registry_type_hint,
)

logger = logging.getLogger("registry")


class RegistryService:
    """镜像仓库服务:定时同步 + CRUD + 扫描报告"""

    _instance = None
    _lock = threading.Lock()

    def __init__(self, db: Database):
        self._db = db
        self._provider_client = None

    # ── 配置读写 ──

    def get_config(self, key: str) -> str | None:
        """读取配置项"""
        with self._db.conn() as conn:
            try:
                row = conn.execute("SELECT value FROM cd_config WHERE key_name=?", (key,)).fetchone()
                return row["value"] if row else None
            except Exception:
                return None

    def set_config(self, key: str, value: str):
        """写入配置项"""
        with self._db.conn() as conn:
            conn.execute(
                "REPLACE INTO cd_config (key_name, value) VALUES (?, ?)",
                (key, value),
            )

    def get_sync_interval(self) -> int:
        """获取同步间隔(分钟),0=关闭.DB 优先,fallback 到环境变量"""
        val = self.get_config("registry_sync_interval")
        if val is not None:
            try:
                return int(val)
            except ValueError:
                pass
        return getattr(settings, "registry_sync_interval", 30)

    def set_sync_interval(self, interval_minutes: int):
        """设置同步间隔并按需重启线程"""
        self.set_config("registry_sync_interval", str(interval_minutes))
        restart_background_sync(interval_minutes)

    def get_registry_meta(self) -> dict:
        """镜像仓库类型与能力开关(静态判断,不连仓库;前端据此隐藏不可用操作)

        registry_type 为契约下发的原样值:harbor | registry | ""(未取到,前端显示「未知」),
        不替前端默认成 harbor,避免把"没取到"伪装成"契约说是 harbor".
        """
        return {"registry_type": registry_type_hint(), "capabilities": registry_capabilities()}

    @property
    def _provider(self):
        """延迟初始化提供方:按 Glue 契约下发的仓库类型选 HarborClient / RegistryV2Provider:
        纯数据库查询不触发 API 探测"""
        if self._provider_client is None:
            try:
                self._provider_client = get_registry_provider()
            except RuntimeError as e:
                logger.error("Registry provider initialization failed", exc_info=e)
                raise HarborUnavailableError(
                    "Registry unreachable. Check://n"
                    f"1. Whether the registry address is reachable ({e})\n"
                    "2. Network connectivity\n"
                    "3. Whether the registry service is running\n"
                ) from e
        return self._provider_client

    # ── 工具 ──

    @staticmethod
    def _to_mysql_dt(iso_str: str) -> str | None:
        """ISO 8601 时间戳 → MySQL DATETIME 字符串(统一归一化为 UTC 墙钟时间)

        空值 / 无法解析的值返回 None(写入 NULL):
        MySQL 的 DATETIME 列不接受空字符串(错误 1292),标准 OCI 仓库(registry:2)
        本就不提供推送/拉取时间,同步时该字段必须按 NULL 入库而不是空串.

        Harbor 返回的 push_time/pull_time 是 UTC(如 '2026-07-17T07:17:04.737Z').
        优先用 fromisoformat 解析,可正确处理 Z 与数值时区偏移(如 +08:00);
        3.10 的 fromisoformat 只认 3/6 位小数秒,而 Harbor 用 Go RFC3339Nano
        去尾零后小数位数不定,解析失败时回退字面量截断.
        """
        if not iso_str:
            return None
        try:
            dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            s = iso_str.replace("T", " ").replace("Z", "")
            if "." in s:
                s = s[: s.index(".")]
            if not s.strip():
                return None
            return s

    # ── 从 CI 映射获取待同步仓库 ──

    @staticmethod
    def _mapped_repo(p: dict) -> str:
        """容器仓库名:Glue 2.11 起字段改名为 registry_repository,旧版为 harbor_repository,双读兼容"""
        return (p.get("registry_repository") or p.get("harbor_repository") or "").strip()

    def _get_ci_repos(self) -> list[dict]:
        """从 CI 映射获取所有已配置镜像仓库的项目(经 API)"""
        projects = get_ci_client().get_projects() or []
        return [{"project": p["job_name"], "repo": self._mapped_repo(p)} for p in projects if self._mapped_repo(p)]

    # ── 同步逻辑 ──

    def sync_repo(self, conn, project: str, repo: str) -> int:
        """同步单个仓库的 artifacts 到数据库,返回新增/更新的数量"""
        try:
            raw = self._provider.list_artifacts(repo)
            logger.info(f"Registry returned {len(raw)} artifacts: {repo}")
        except HarborUnavailableError:
            raise
        except RegistryPermissionDeniedError:
            raise
        except Exception as e:
            logger.error(f"Sync failed for {repo}: {e}")
            return 0

        current: dict[str, dict] = {}
        for art in raw:
            if not isinstance(art, dict):
                raise HarborUnavailableError(f"Sync failed for {repo}: unexpected artifact response format")
            tag = art.get("tag")
            if not tag:
                continue
            current[tag] = {
                **art,
                "push_time": self._to_mysql_dt(art.get("push_time", "")),
                "pull_time": self._to_mysql_dt(art.get("pull_time", "")),
            }

        rows = conn.execute(
            "SELECT id FROM cd_registry_repositories WHERE project_name=? AND repo_name=?", (project, repo)
        ).fetchall()
        if rows:
            repo_id = rows[0]["id"]
        else:
            cur = conn.execute(
                "INSERT INTO cd_registry_repositories(project_name,repo_name) VALUES (?,?)", (project, repo)
            )
            repo_id = cur.lastrowid

        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        for art in current.values():
            values = (
                repo_id,
                art["tag"],
                art.get("digest") or "",
                art.get("artifact_id") or 0,
                art.get("artifact_digest") or "",
                art["size_bytes"],
                art["push_time"],
                art["pull_time"],
                art["scan_status"],
                art["scan_severity"],
                art["vuln_critical"],
                art["vuln_high"],
                art["vuln_medium"],
                art["vuln_low"],
                art["vuln_fixable"],
                now,
            )
            if self._db.driver == "mysql":
                conn.execute(
                    """INSERT INTO cd_registry_artifacts
                    (repo_id,tag,digest,artifact_id,artifact_digest,size_bytes,push_time,pull_time,
                     scan_status,scan_severity,vuln_critical,vuln_high,vuln_medium,vuln_low,vuln_fixable,last_sync)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON DUPLICATE KEY UPDATE digest=VALUES(digest),artifact_id=VALUES(artifact_id),
                    artifact_digest=VALUES(artifact_digest),size_bytes=VALUES(size_bytes),push_time=VALUES(push_time),
                    pull_time=VALUES(pull_time),scan_status=VALUES(scan_status),scan_severity=VALUES(scan_severity),
                    vuln_critical=VALUES(vuln_critical),vuln_high=VALUES(vuln_high),vuln_medium=VALUES(vuln_medium),
                    vuln_low=VALUES(vuln_low),vuln_fixable=VALUES(vuln_fixable),last_sync=VALUES(last_sync)""",
                    values,
                )
            else:
                conn.execute(
                    """INSERT INTO cd_registry_artifacts
                    (repo_id,tag,digest,artifact_id,artifact_digest,size_bytes,push_time,pull_time,
                     scan_status,scan_severity,vuln_critical,vuln_high,vuln_medium,vuln_low,vuln_fixable,last_sync)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(repo_id,tag) DO UPDATE SET digest=excluded.digest,artifact_id=excluded.artifact_id,
                    artifact_digest=excluded.artifact_digest,size_bytes=excluded.size_bytes,push_time=excluded.push_time,
                    pull_time=excluded.pull_time,scan_status=excluded.scan_status,scan_severity=excluded.scan_severity,
                    vuln_critical=excluded.vuln_critical,vuln_high=excluded.vuln_high,vuln_medium=excluded.vuln_medium,
                    vuln_low=excluded.vuln_low,vuln_fixable=excluded.vuln_fixable,last_sync=excluded.last_sync""",
                    values,
                )

        current_tags = set(current)
        if current_tags:
            placeholders = ",".join("?" for _ in current_tags)
            conn.execute(
                f"DELETE FROM cd_registry_artifacts WHERE repo_id=? AND tag NOT IN ({placeholders})",  # nosec
                (repo_id, *current_tags),
            )
        else:
            conn.execute("DELETE FROM cd_registry_artifacts WHERE repo_id=?", (repo_id,))

        return len(current)

    def sync_all(self) -> dict:
        """全量同步所有 CI 映射的仓库"""
        with self._db.conn() as conn:
            try:
                ci_repos = self._get_ci_repos()
                mapped = {(r["project"], r["repo"]) for r in ci_repos}
                all_repos = conn.execute("SELECT id, project_name, repo_name FROM cd_registry_repositories").fetchall()
                for r in all_repos:
                    if (r["project_name"], r["repo_name"]) not in mapped:
                        conn.execute("DELETE FROM cd_registry_artifacts WHERE repo_id=?", (r["id"],))
                        conn.execute("DELETE FROM cd_registry_repositories WHERE id=?", (r["id"],))

                conn.execute(
                    """DELETE FROM cd_registry_repositories WHERE NOT EXISTS
                       (SELECT 1 FROM cd_registry_artifacts WHERE repo_id=cd_registry_repositories.id)"""
                )

                total = 0
                errors = []
                for cr in ci_repos:
                    try:
                        n = self.sync_repo(conn, cr["project"], cr["repo"])
                        total += n
                        logger.info(f"Synced {cr['repo']}: {n} items")
                    except HarborUnavailableError:
                        raise
                    except RegistryPermissionDeniedError as e:
                        raise e
                    except Exception as e:
                        errors.append(cr["repo"])
                        logger.error(f"Sync failed for {cr['repo']}", exc_info=e)
                return {"ok": True, "total": total, "repos": len(ci_repos), "errors": errors}
            except HarborUnavailableError:
                return {
                    "ok": False,
                    "error": "Registry unreachable. Check network connectivity and the registry service status",
                    "error_key": "errors.harbor_unavailable",
                }
            except RegistryPermissionDeniedError as e:
                logger.error("Registry access denied (account has no query permission)", exc_info=e)
                return {
                    "ok": False,
                    "error": "The registry account has no query permission. Check its credentials and repository access",
                    "error_key": "errors.registry_permission_denied",
                }
            except CiClientError as e:
                logger.error("CI service unavailable while fetching repository mappings", exc_info=e)
                return {
                    "ok": False,
                    "error": "CI service unavailable; cannot fetch repository mappings. Please contact the administrator",
                    "error_key": "errors.ci_service_unavailable",
                }

    def sync_for_project(self, project: str) -> dict:
        """增量同步指定项目/仓库的仓库(支持按 job_name 或 harbor_repository 匹配)"""
        with self._db.conn() as conn:
            try:
                ci_repos = self._get_ci_repos()
            except CiClientError as e:
                logger.error("CI service unavailable while fetching repository mappings", exc_info=e)
                return {
                    "ok": False,
                    "error": "CI service unavailable; cannot fetch repository mappings. Please contact the administrator",
                    "error_key": "errors.ci_service_unavailable",
                }
            matched = [
                cr
                for cr in ci_repos
                if cr["project"] == project or cr["repo"] == project or cr["repo"].startswith(project + "/")
            ]
            if not matched:
                return {
                    "ok": False,
                    "error": "No registry mapping found for this project",
                    "error_key": "registry.projectRepoMappingNotFound",
                }
            placeholders = ",".join("?" for _ in matched)
            conn.execute(
                f"""DELETE FROM cd_registry_repositories
                    WHERE NOT EXISTS
                      (SELECT 1 FROM cd_registry_artifacts WHERE repo_id=cd_registry_repositories.id)
                      AND (project_name=? OR repo_name IN ({placeholders}))""",
                (project, *(cr["repo"] for cr in matched)),
            )
            try:
                total = 0
                for cr in matched:
                    n = self.sync_repo(conn, cr["project"], cr["repo"])
                    total += n
                return {"ok": True, "total": total}
            except HarborUnavailableError:
                return {
                    "ok": False,
                    "error": "Registry unreachable. Check network connectivity and the registry service status",
                    "error_key": "errors.harbor_unavailable",
                }
            except RegistryPermissionDeniedError as e:
                logger.error("Registry access denied (account has no query permission)", exc_info=e)
                return {
                    "ok": False,
                    "error": "The registry account has no query permission. Check its credentials and repository access",
                    "error_key": "errors.registry_permission_denied",
                }

    # ── 查询 ──

    def get_repositories(self) -> dict:
        """获取仓库列表(来自数据库),返回 {'repositories': [...], 'last_sync': '...'}"""
        with self._db.conn() as conn:
            try:
                ci_repos = self._get_ci_repos()
            except CiClientError:
                return {"repositories": [], "last_sync": ""}
            mapped = {(r["project"], r["repo"]) for r in ci_repos}

            # 全局最后同步时间
            sync_row = conn.execute("SELECT MAX(last_sync) AS last_sync FROM cd_registry_artifacts").fetchone()
            last_sync = sync_row["last_sync"] or ""

            if not mapped:
                return {"repositories": [], "last_sync": last_sync}

            rows = conn.execute(
                """SELECT r.id, r.project_name, r.repo_name,
                    COUNT(a.id) AS tag_count,
                    MAX(a.push_time) AS latest_push
                FROM cd_registry_repositories r
                LEFT JOIN cd_registry_artifacts a ON a.repo_id=r.id
                GROUP BY r.id
                ORDER BY r.project_name, r.repo_name"""
            ).fetchall()

            result = []
            for row in rows:
                key = (row["project_name"], row["repo_name"])
                if key not in mapped:
                    continue
                result.append(
                    {
                        "id": row["id"],
                        "project": row["project_name"],
                        "repo": row["repo_name"],
                        "tag_count": row["tag_count"] or 0,
                        "latest_push": row["latest_push"] or "",
                    }
                )
            return {"repositories": result, "last_sync": last_sync}

    def get_artifacts(self, repo_id: int, page: int = 1, page_size: int = 20) -> dict:
        """获取指定仓库的 artifact/tag 列表(分页)"""
        page = max(1, page)
        page_size = min(max(1, page_size), 100)
        with self._db.conn() as conn:
            total = conn.execute(
                "SELECT COUNT(*) as cnt FROM cd_registry_artifacts WHERE repo_id=?", (repo_id,)
            ).fetchone()["cnt"]

            offset = (page - 1) * page_size
            rows = conn.execute(
                """SELECT a.*, r.project_name, r.repo_name
                FROM cd_registry_artifacts a
                JOIN cd_registry_repositories r ON r.id=a.repo_id
                WHERE a.repo_id=?
                ORDER BY a.push_time DESC
                LIMIT ? OFFSET ?""",
                (repo_id, page_size, offset),
            ).fetchall()
            items = [
                {
                    "id": row["id"],
                    "tag": row["tag"],
                    "digest": row["digest"],
                    "size_bytes": row["size_bytes"],
                    "size_mb": round((row["size_bytes"] or 0) / 1048576, 2),
                    "push_time": row["push_time"],
                    "pull_time": row["pull_time"],
                    "scan_status": row["scan_status"],
                    "scan_severity": row["scan_severity"],
                    "vuln_critical": row["vuln_critical"],
                    "vuln_high": row["vuln_high"],
                    "vuln_medium": row["vuln_medium"],
                    "vuln_low": row["vuln_low"],
                    "vuln_fixable": row["vuln_fixable"],
                    "project": row["project_name"],
                    "repo": row["repo_name"],
                }
                for row in rows
            ]
            total_pages = max(1, (total + page_size - 1) // page_size)
            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
                "total_pages": total_pages,
            }

    @staticmethod
    def _norm_summary(raw_summary: dict) -> dict:
        """规范化 Harbor summary:支持大小写 key 和嵌套 summary"""
        if not raw_summary:
            return {}
        nested = raw_summary.get("summary") or {}
        c = raw_summary.get("critical", raw_summary.get("Critical", nested.get("Critical", 0)))
        h = raw_summary.get("high", raw_summary.get("High", nested.get("High", 0)))
        m = raw_summary.get("medium", raw_summary.get("Medium", nested.get("Medium", 0)))
        low = raw_summary.get("low", raw_summary.get("Low", nested.get("Low", 0)))
        total = raw_summary.get("total", c + h + m + low)
        fixable = raw_summary.get("fixable", 0)
        return {"critical": c, "high": h, "medium": m, "low": low, "total": total, "fixable": fixable}

    def get_scan_report(self, repo_id: int, tag: str) -> dict | None:
        """先读数据库缓存,再实时请求镜像仓库获取详情(优先 Harbor 最新数据)"""
        if not registry_capabilities().get("scan"):
            return {
                "error": "Vulnerability scanning is not supported for this registry type (registry)",
                "error_key": "errors.scan_unsupported",
            }
        with self._db.conn() as conn:
            row = conn.execute(
                """SELECT a.scan_status, a.scan_severity, a.vuln_critical, a.vuln_high,
                          a.vuln_medium, a.vuln_low, a.vuln_fixable, a.digest,
                          r.repo_name, r.project_name
                   FROM cd_registry_artifacts a
                   JOIN cd_registry_repositories r ON a.repo_id = r.id
                   WHERE a.repo_id=? AND a.tag=?""",
                (repo_id, tag),
            ).fetchone()
            if not row:
                return {
                    "error": "Tag not found",
                    "error_key": "errors.tag_not_found",
                }

            c, h, m, low = (
                (row["vuln_critical"] or 0),
                (row["vuln_high"] or 0),
                (row["vuln_medium"] or 0),
                (row["vuln_low"] or 0),
            )
            digest = row["digest"] or ""
            repo_name = row["repo_name"] or ""
            if "/" in repo_name:
                harbor_project, harbor_repo = repo_name.split("/", 1)
            else:
                harbor_project = harbor_repo = repo_name
            harbor_url = (
                f"{self._provider.base_url}/harbor/projects/"
                f"{urllib.parse.quote(harbor_project, safe='')}"
                f"/repositories/{urllib.parse.quote(harbor_repo, safe='')}"
                f"/artifacts/{urllib.parse.quote(digest, safe='')}?tab=vulnerabilities"
            )
            db_summary = {
                "critical": c,
                "high": h,
                "medium": m,
                "low": low,
                "total": c + h + m + low,
                "fixable": row["vuln_fixable"] or 0,
            }

            harbor_unavailable = False
            try:
                live = self._provider.get_scan_report(row["repo_name"], tag)
                if live:
                    live_summary = self._norm_summary(live.get("summary") or {})
                    has_live_data = live.get("vulnerabilities") or live_summary["total"] > 0
                    if has_live_data:
                        live["summary"] = live_summary if live_summary["total"] > 0 else db_summary
                        live["harbor_url"] = harbor_url
                        live["scan_status"] = row["scan_status"] or live.get("scan_status", "")
                        live["severity"] = row["scan_severity"] or live.get("severity", "")
                        return live
            except HarborUnavailableError as e:
                logger.warning(f"Registry unreachable; falling back to the database cache: {e}")
                harbor_unavailable = True
            except Exception as e:
                logger.warning(f"Failed to fetch live scan details; falling back to the summary: {e}")

            result = {
                "scan_status": row["scan_status"] or "",
                "severity": row["scan_severity"] or "",
                "summary": db_summary,
                "harbor_url": harbor_url,
                "digest": digest,
            }
            if harbor_unavailable:
                result["warning"] = "Registry unreachable; showing cached data, which may be outdated"
                result["warning_key"] = "registry.cacheWarning"
            return result

    def trigger_scan(self, repo_id: int, tag: str) -> dict:
        """触发镜像仓库重新扫描该 artifact(仅 Harbor 提供该接口)"""
        if not registry_capabilities().get("scan"):
            return {
                "ok": False,
                "error": "Vulnerability scanning is not supported for this registry type (registry)",
                "error_key": "errors.scan_unsupported",
            }
        with self._db.conn() as conn:
            try:
                row = conn.execute(
                    """SELECT r.repo_name
                       FROM cd_registry_artifacts a
                       JOIN cd_registry_repositories r ON a.repo_id = r.id
                       WHERE a.repo_id=? AND a.tag=?""",
                    (repo_id, tag),
                ).fetchone()
                if not row:
                    return {
                        "ok": False,
                        "error": "Tag not found",
                        "error_key": "errors.tag_not_found",
                    }

                self._provider.trigger_scan(row["repo_name"], tag)
                return {
                    "ok": True,
                    "detail": "Scan triggered. Wait for the registry to finish before viewing the report",
                    "detail_key": "registry.scanTriggeredDetail",
                }
            except HarborUnavailableError as e:
                logger.warning(f"Scan trigger failed (registry unreachable): {e}")
                return {
                    "ok": False,
                    "error": "Registry unreachable; cannot trigger scan",
                    "error_key": "errors.harbor_unavailable",
                }
            except Exception as e:
                logger.error("Scan trigger failed", exc_info=e)
                return {
                    "ok": False,
                    "error": "Scan trigger failed. Please contact the administrator",
                    "error_key": "errors.scan_trigger_failed",
                }


# ── 后台定时同步 ──

_sync_thread = None
_sync_stop = threading.Event()
_sync_db_factory = None


def _default_db_factory():
    return Database()


def _sync_worker(db_factory, interval_minutes: int):
    """后台线程:定时全量同步"""
    try:
        while not _sync_stop.is_set():
            _sync_stop.wait(interval_minutes * 60)
            if _sync_stop.is_set():
                break
            try:
                from backend.dlock import acquire

                if not acquire(db_factory(), "registry_sync", ttl_seconds=max(interval_minutes * 180, 120)):
                    continue
                svc = RegistryService(db_factory())
                result = svc.sync_all()
                if result.get("ok"):
                    logger.info(f"Scheduled sync complete: {result['total']} artifacts, {result['repos']} repos")
                else:
                    logger.warning(f"Scheduled sync aborted: {result.get('error') or 'unknown reason'}")
            except HarborUnavailableError as e:
                logger.warning(f"Scheduled sync skipped (registry unreachable): {e}")
            except Exception as e:
                logger.error(f"Scheduled sync error: {e}")
    finally:
        try:
            from backend.dlock import release

            release(db_factory(), "registry_sync")
        except Exception:
            pass


def start_background_sync(db_factory, interval: int | None = None):
    """启动后台定时同步线程"""
    global _sync_thread, _sync_stop, _sync_db_factory
    _sync_db_factory = db_factory
    interval = int(getattr(settings, "registry_sync_interval", 30)) if interval is None else int(interval)
    if interval <= 0:
        logger.info("Scheduled sync disabled (interval=0)")
        return
    _sync_stop.clear()
    _sync_thread = threading.Thread(
        target=_sync_worker,
        args=(db_factory, interval),
        daemon=True,
        name="registry-sync",
    )
    _sync_thread.start()
    logger.info(f"Scheduled sync started (every {interval} minutes)")


def restart_background_sync(interval: int):
    """根据新间隔重启定时同步线程"""
    global _sync_thread, _sync_stop, _sync_db_factory
    if _sync_thread and _sync_thread.is_alive():
        _sync_stop.set()
        _sync_thread.join(timeout=5)
        _sync_stop.clear()
    if _sync_db_factory is None:
        _sync_db_factory = _default_db_factory
    if interval > 0:
        start_background_sync(_sync_db_factory, interval)
        logger.info(f"Scheduled sync interval updated to {interval} minutes")
    else:
        _sync_thread = None
        logger.info("Scheduled sync disabled")


def stop_background_sync():
    global _sync_stop
    _sync_stop.set()
