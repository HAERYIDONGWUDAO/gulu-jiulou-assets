#!/usr/bin/env python3
"""双仓镜像同步：私有 gulu-jiulou-data/data/{orders,reservations,tombstones}
<-> 公开 gulu-jiulou-assets/{orders,reservations,tombstones}，
及菜单私有 data/dishes.json <-> 公开 dishes.json。

规则：同名内容一致跳过；不一致以 updatedAt（缺省 createTime）新者为准双向同步；
墓碑优先：有墓碑的订单/预定文件两边都删，墓碑本身双向同步。
菜单以 updatedAt 新者为准（平局私有优先），deleted 名单两边取并集保留，
已删菜从 added 里剔除防复活。
幂等：无变化不提交。可被 cron 反复调用。
凭据走 Actions secret 环境变量 MIRROR_TOKEN，不落代码。
"""
import base64, json, os, sys, urllib.request, urllib.error
from datetime import datetime, timezone

TOKEN = os.environ.get("MIRROR_TOKEN") or os.environ.get("GITHUB_TOKEN")
if not TOKEN:
    raise SystemExit("MIRROR_TOKEN env not set")

BASE = "https://api.github.com"
PRIVATE = "HAERYIDONGWUDAO/gulu-jiulou-data"
PUBLIC = "HAERYIDONGWUDAO/gulu-jiulou-assets"
DIRS = ["orders", "reservations", "tombstones"]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


def call(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "gulu-mirror-sync"}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=60) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        return e.code, {"error_body": e.read().decode("utf-8", "replace")[:500]}


def repo_path(repo, dirname):
    return f"data/{dirname}" if repo == PRIVATE else dirname


def list_dir(repo, dirname):
    """返回 {filename: sha}，目录不存在返回 {}"""
    status, data = call("GET", f"/repos/{repo}/contents/{repo_path(repo, dirname)}")
    if status == 404:
        return {}
    if status != 200 or not isinstance(data, list):
        raise RuntimeError(f"list {repo} {dirname} failed: {status} {data}")
    return {f["name"]: f["sha"] for f in data if f.get("type") == "file" and f["name"].endswith(".json")}


def get_file(repo, dirname, name):
    status, data = call("GET", f"/repos/{repo}/contents/{repo_path(repo, dirname)}/{name}")
    if status == 404:
        return None, None
    if status != 200:
        raise RuntimeError(f"get {repo} {dirname}/{name} failed: {status} {data}")
    content = base64.b64decode(data.get("content", "")).decode("utf-8", "replace")
    return content, data.get("sha")


def put_file(repo, dirname, name, content, sha=None):
    body = {"message": f"mirror sync {dirname}/{name}",
            "content": base64.b64encode(content.encode()).decode()}
    if sha:
        body["sha"] = sha
    status, data = call("PUT", f"/repos/{repo}/contents/{repo_path(repo, dirname)}/{name}", body)
    if status not in (200, 201):
        raise RuntimeError(f"put {repo} {dirname}/{name} failed: {status} {data}")
    return status


def delete_file(repo, dirname, name, sha):
    body = {"message": f"mirror sync delete {dirname}/{name}", "sha": sha}
    status, data = call("DELETE", f"/repos/{repo}/contents/{repo_path(repo, dirname)}/{name}", body)
    if status not in (200, 404):
        raise RuntimeError(f"delete {repo} {dirname}/{name} failed: {status} {data}")
    return status


def ts_of(content):
    """取 updatedAt/createTime 转毫秒数，解析不了返回 0"""
    try:
        obj = json.loads(content)
    except Exception:
        return 0
    for key in ("updatedAt", "createTime", "createdAt", "time"):
        v = obj.get(key)
        if v is None:
            continue
        if isinstance(v, (int, float)):
            return v if v > 1e12 else v * 1000
        if isinstance(v, str):
            s = v.strip().replace("Z", "+00:00")
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc).timestamp() * 1000
                except ValueError:
                    pass
            try:
                return datetime.fromisoformat(s).timestamp() * 1000
            except ValueError:
                continue
    return 0


def canon(content):
    try:
        return json.dumps(json.loads(content), ensure_ascii=False, sort_keys=True)
    except Exception:
        return content.strip()


def sync_dir(dirname, tombstone_ids, stats):
    priv = list_dir(PRIVATE, dirname)
    pub = list_dir(PUBLIC, dirname)
    for name in sorted(set(priv) | set(pub)):
        stem = name[:-5]
        if dirname != "tombstones" and stem in tombstone_ids:
            if name in priv:
                delete_file(PRIVATE, dirname, name, priv[name]); stats["deleted"] += 1
                print(f"delete private {dirname}/{name} (tombstone)")
            if name in pub:
                delete_file(PUBLIC, dirname, name, pub[name]); stats["deleted"] += 1
                print(f"delete public {dirname}/{name} (tombstone)")
            continue
        p_content, p_sha = get_file(PRIVATE, dirname, name) if name in priv else (None, None)
        q_content, q_sha = get_file(PUBLIC, dirname, name) if name in pub else (None, None)
        if p_content is not None and q_content is not None:
            if canon(p_content) == canon(q_content):
                stats["skipped"] += 1
                continue
            # 不一致：updatedAt 新者为准，平局私有优先
            if ts_of(q_content) > ts_of(p_content):
                put_file(PRIVATE, dirname, name, q_content, p_sha)
                stats["to_private"] += 1
                print(f"public -> private {dirname}/{name} (newer)")
            else:
                put_file(PUBLIC, dirname, name, p_content, q_sha)
                stats["to_public"] += 1
                print(f"private -> public {dirname}/{name} (newer)")
        elif p_content is not None:
            put_file(PUBLIC, dirname, name, p_content)
            stats["to_public"] += 1
            print(f"private -> public {dirname}/{name}")
        elif q_content is not None:
            put_file(PRIVATE, dirname, name, q_content)
            stats["to_private"] += 1
            print(f"public -> private {dirname}/{name}")


def get_path(repo, path):
    status, data = call("GET", f"/repos/{repo}/contents/{path}")
    if status == 404:
        return None, None
    if status != 200:
        raise RuntimeError(f"get {repo} {path} failed: {status} {data}")
    return base64.b64decode(data.get("content", "")).decode("utf-8", "replace"), data.get("sha")


def put_path(repo, path, content, sha=None):
    body = {"message": f"mirror sync {path}",
            "content": base64.b64encode(content.encode()).decode()}
    if sha:
        body["sha"] = sha
    status, data = call("PUT", f"/repos/{repo}/contents/{path}", body)
    if status not in (200, 201):
        raise RuntimeError(f"put {repo} {path} failed: {status} {data}")
    return status


def sync_dishes(stats):
    """菜单 dishes.json 双向同步，返回 (added 数, deleted 数)"""
    p_content, p_sha = get_path(PRIVATE, "data/dishes.json")
    q_content, q_sha = get_path(PUBLIC, "dishes.json")
    if p_content is None and q_content is None:
        return 0, 0

    def parse(content):
        try:
            obj = json.loads(content) if content else {}
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    p_obj, q_obj = parse(p_content), parse(q_content)
    # updatedAt 新者为准，平局私有优先
    winner = q_obj if ts_of(q_content or "") > ts_of(p_content or "") else p_obj
    merged = dict(winner)
    deleted = []
    for src in (p_obj, q_obj):
        for d in src.get("deleted") or []:
            if d not in deleted:
                deleted.append(d)
    if deleted:
        merged["deleted"] = deleted
        merged["added"] = [a for a in merged.get("added") or []
                            if not (isinstance(a, dict) and a.get("id") in deleted)]
    content = json.dumps(merged, ensure_ascii=False, indent=2) + "\n"
    if p_content is None or canon(p_content) != canon(content):
        put_path(PRIVATE, "data/dishes.json", content, p_sha)
        stats["to_private"] += 1
        print("dishes -> private data/dishes.json")
    if q_content is None or canon(q_content) != canon(content):
        put_path(PUBLIC, "dishes.json", content, q_sha)
        stats["to_public"] += 1
        print("dishes -> public dishes.json")
    if p_content is not None and q_content is not None and \
            canon(p_content) == canon(q_content) == canon(content):
        stats["skipped"] += 1
    return len(merged.get("added") or []), len(deleted)


def main():
    stats = {"to_public": 0, "to_private": 0, "deleted": 0, "skipped": 0}
    # 先同步墓碑，拿到墓碑全集
    sync_dir("tombstones", set(), stats)
    tombstone_ids = {n[:-5] for n in list_dir(PRIVATE, "tombstones")} | \
                    {n[:-5] for n in list_dir(PUBLIC, "tombstones")}
    sync_dir("orders", tombstone_ids, stats)
    sync_dir("reservations", tombstone_ids, stats)
    dishes_added, dishes_deleted = sync_dishes(stats)
    print(json.dumps({"ok": True, "tombstones": len(tombstone_ids),
                      "dishes_added": dishes_added, "dishes_deleted": dishes_deleted,
                      **stats}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
