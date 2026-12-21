"""緊急脆弱性の見張り（1時間ごとにGitHub Actionsから実行）。

AIは使わない。公開データを取ってきて、条件に合うCVEだけを
data/urgent_queue.csv に「未処理」として積む。記事を書くのは
Claudeの定期タスク（prompts/urgent_vuln_task.md）の役目。

緊急の基準（2026-12-21 運営者の決定）
  - CVSS 9.5以上            → 無条件で採用
  - CVSS 9.0以上 9.5未満    → CISA KEVに載っている、または Reddit で話題（どちらか）
  CVSSはCNAの値を優先し、なければNVD。v3.xがなければv4.0を使う。

対象にするCVE
  - NVDで直近 LOOKBACK_HOURS 時間に公開・更新され、公開から14日以内のもの
  - KEVに直近 KEV_RECENT_DAYS 日以内に追加されたもの（公開日は問わない）

重複を避けるため、台帳・候補CSV・記事フォルダ・キューのどこかに
同じCVE番号があるものは積まない。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

import requests

JST = dt.timezone(dt.timedelta(hours=9))
UTC = dt.timezone.utc

KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
NVD_URL = "https://services.nvd.nist.gov/rest/json/cves/2.0"
NVD_SOURCE = "nvd@nist.gov"
# CVEレコードの CISA-ADP（Vulnrichment）の識別子。CNAの値と区別する。
CISA_ADP_SOURCE = "134c704f-9b21-4f2e-91b3-4a467353bcc0"
REDDIT_SUBS = "netsec+cybersecurity"
USER_AGENT = "cybernote-urgent-vuln-watch/1.0 (+https://www.cybernote.click/)"

QUEUE_COLUMNS = [
    "検知日時JST", "CVE", "CVSS", "CVSS版", "評価元", "判定理由",
    "KEV追加日", "Reddit件数", "公表日", "製品", "概要", "NVD_URL",
    "状態", "記事No", "備考",
]
CVE_RE = re.compile(r"CVE-\d{4}-\d{4,}", re.IGNORECASE)


# ---------------------------------------------------------------- 判定

def pick_cvss(metrics: dict[str, Any]) -> tuple[float | None, str, str]:
    """NVDのmetricsから採用するCVSS基本値を選ぶ。

    優先順: CNAのv3.x → CNAのv4.0 → NVDのv3.x → NVDのv4.0 → CISA-ADP。
    戻り値は (基本値, 版, 評価元)。
    """
    def entries(keys: list[str]) -> list[tuple[str, dict[str, Any]]]:
        out = []
        for key in keys:
            for item in metrics.get(key, []) or []:
                out.append((key, item))
        return out

    v3 = entries(["cvssMetricV31", "cvssMetricV30"])
    v4 = entries(["cvssMetricV40"])

    def kind(item: dict[str, Any]) -> str:
        src = (item.get("source") or "").lower()
        if src == NVD_SOURCE:
            return "NVD"
        if src == CISA_ADP_SOURCE:
            return "CISA-ADP"
        return "CNA"

    def version_of(key: str, item: dict[str, Any]) -> str:
        return str((item.get("cvssData") or {}).get("version") or key[-2:].replace("V", ""))

    for want_kind in ("CNA", "NVD", "CISA-ADP"):
        for group in (v3, v4):
            for key, item in group:
                if kind(item) != want_kind:
                    continue
                score = (item.get("cvssData") or {}).get("baseScore")
                if score is None:
                    continue
                source = want_kind if want_kind != "CNA" else f"CNA（{item.get('source')}）"
                return float(score), version_of(key, item), source
    return None, "", ""


def decide(score: float | None, in_kev: bool, reddit_hits: int,
           reddit_min: int = 1) -> str:
    """緊急として積むかを決める。積むなら理由、積まないなら空文字。"""
    if score is None:
        return ""
    if score >= 9.5:
        return "CVSS9.5以上"
    if score >= 9.0:
        reasons = []
        if in_kev:
            reasons.append("KEV掲載")
        if reddit_hits >= reddit_min:
            reasons.append(f"Reddit話題（{reddit_hits}件）")
        if reasons:
            return "CVSS9.0以上＋" + "・".join(reasons)
    return ""


def cpe_products(cve: dict[str, Any]) -> list[str]:
    """NVDのCPEから「ベンダー:製品」の一覧を取る（NVDの分析前は空のことが多い）。"""
    out: list[str] = []
    for conf in cve.get("configurations", []) or []:
        for node in conf.get("nodes", []) or []:
            for match in node.get("cpeMatch", []) or []:
                parts = (match.get("criteria") or "").split(":")
                if len(parts) > 4 and match.get("vulnerable", True):
                    item = f"{parts[3]}:{parts[4]}"
                    if item not in out:
                        out.append(item)
    return out


def load_vendors(path: Path) -> list[str]:
    if not path.exists():
        return []
    words = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip().lower()
        if line and not line.startswith("#"):
            words.append(line)
    return words


def popular_match(products: list[str], summary: str, vendors: list[str]) -> str:
    """日本で知名度・普及がある製品か。当たった語を返す（無ければ空）。

    CPEがあればCPEで判定し、無ければ英語の説明文で判定する。説明文は
    「Apache」「PHP」など一般的な語が部品名として出るだけのこともあるので、
    最終判断はClaude側が一次情報で行う。
    """
    if not vendors:
        return "（判定リストなし）"
    if products:
        hay = " ".join(p.replace("_", " ") for p in products).lower()
    else:
        hay = summary.lower()
    for word in vendors:
        if re.search(r"(?<![a-z0-9])" + re.escape(word) + r"(?![a-z0-9])", hay):
            return word
    return ""


# ---------------------------------------------------------------- 取得

def http_get(session: requests.Session, url: str, **kwargs: Any) -> requests.Response:
    last: Exception | None = None
    for attempt in range(3):
        try:
            resp = session.get(url, timeout=60, **kwargs)
            if resp.status_code in (429, 503):
                time.sleep(10 * (attempt + 1))
                continue
            return resp
        except requests.RequestException as exc:  # 通信エラーは数回だけ待って再試行
            last = exc
            time.sleep(5 * (attempt + 1))
    if last:
        raise last
    return resp


def fetch_kev(session: requests.Session) -> dict[str, str]:
    """KEV掲載CVE → 追加日（YYYY-MM-DD）。"""
    resp = http_get(session, KEV_URL)
    resp.raise_for_status()
    return {
        v["cveID"].upper(): v.get("dateAdded", "")
        for v in resp.json().get("vulnerabilities", [])
        if v.get("cveID")
    }


def nvd_iso(t: dt.datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def fetch_nvd(session: requests.Session, params: dict[str, str]) -> list[dict[str, Any]]:
    headers = {}
    if os.environ.get("NVD_API_KEY"):
        headers["apiKey"] = os.environ["NVD_API_KEY"]
    items: list[dict[str, Any]] = []
    start = 0
    while True:
        resp = http_get(session, NVD_URL, params={**params, "startIndex": str(start)}, headers=headers)
        resp.raise_for_status()
        data = resp.json()
        items.extend(v["cve"] for v in data.get("vulnerabilities", []))
        start += int(data.get("resultsPerPage", 0) or 0)
        if not data.get("resultsPerPage") or start >= int(data.get("totalResults", 0)):
            break
        # キー無しは30秒に5回まで。間を空ける
        time.sleep(1 if headers else 7)
    return items


def reddit_token(session: requests.Session) -> str:
    cid = os.environ.get("REDDIT_CLIENT_ID", "")
    secret = os.environ.get("REDDIT_CLIENT_SECRET", "")
    if not (cid and secret):
        return ""
    resp = session.post(
        "https://www.reddit.com/api/v1/access_token",
        auth=(cid, secret),
        data={"grant_type": "client_credentials"},
        timeout=30,
    )
    if not resp.ok:
        print(f"::warning title=Reddit認証失敗::HTTP {resp.status_code}")
        return ""
    return resp.json().get("access_token", "")


def reddit_hits(session: requests.Session, cve: str, token: str) -> int | None:
    """r/netsec と r/cybersecurity の直近1週間で、CVE番号を含む投稿の数。

    取得できないときは None（話題とはみなさない）。
    """
    params = {"q": f'"{cve}"', "restrict_sr": "1", "sort": "new", "t": "week", "limit": "25"}
    if token:
        url = f"https://oauth.reddit.com/r/{REDDIT_SUBS}/search"
        headers = {"Authorization": f"bearer {token}"}
    else:
        url = f"https://www.reddit.com/r/{REDDIT_SUBS}/search.json"
        headers = {}
    try:
        resp = http_get(session, url, params=params, headers=headers)
    except requests.RequestException:
        return None
    if not resp.ok:
        return None
    posts = resp.json().get("data", {}).get("children", [])
    count = 0
    for post in posts:
        d = post.get("data", {})
        text = f"{d.get('title', '')} {d.get('selftext', '')} {d.get('url', '')}"
        if cve.lower() in text.lower():
            count += 1
    return count


# ---------------------------------------------------------------- 重複確認

def known_cves(repo_root: Path, paths: list[Path], articles_dir: Path) -> set[str]:
    found: set[str] = set()
    for path in paths:
        if path.exists():
            found.update(m.upper() for m in CVE_RE.findall(path.read_text(encoding="utf-8-sig", errors="ignore")))
    if articles_dir.exists():
        for md in articles_dir.glob("*.md"):
            found.update(m.upper() for m in CVE_RE.findall(md.read_text(encoding="utf-8", errors="ignore")))
            found.update(m.upper() for m in CVE_RE.findall(md.name))
    return found


def read_queue(path: Path) -> list[dict[str, str]]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def write_queue(path: Path, rows: list[dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=QUEUE_COLUMNS, lineterminator="\n", extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


# ---------------------------------------------------------------- 本体

def english_summary(cve: dict[str, Any]) -> str:
    for d in cve.get("descriptions", []):
        if d.get("lang") == "en":
            return re.sub(r"\s+", " ", d.get("value", ""))[:200]
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--project", default="projects/cybernote-security-news")
    parser.add_argument("--lookback-hours", type=int, default=int(os.environ.get("LOOKBACK_HOURS", "26")))
    parser.add_argument("--kev-recent-days", type=int, default=int(os.environ.get("KEV_RECENT_DAYS", "3")))
    parser.add_argument("--max-age-days", type=int, default=14)
    parser.add_argument("--expire-hours", type=int, default=int(os.environ.get("QUEUE_EXPIRE_HOURS", "48")))
    parser.add_argument("--reddit-min", type=int, default=int(os.environ.get("REDDIT_MIN_POSTS", "1")))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    root = Path(args.repo_root).resolve()
    project = root / args.project
    data_dir = project / "data"
    queue_path = data_dir / "urgent_queue.csv"
    now = dt.datetime.now(UTC)

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    queue = read_queue(queue_path)
    changed = False

    # 古い未処理は期限切れにする（記事にするなら速報性があるうちに）
    for row in queue:
        if row.get("状態") != "未処理":
            continue
        try:
            seen = dt.datetime.strptime(row["検知日時JST"], "%Y-%m-%d %H:%M").replace(tzinfo=JST)
        except (KeyError, ValueError):
            continue
        if now - seen > dt.timedelta(hours=args.expire_hours):
            row["状態"] = "期限切れ"
            row["備考"] = (row.get("備考", "") + f" {args.expire_hours}時間以内に記事化されず").strip()
            changed = True

    kev = fetch_kev(session)
    kev_recent = {
        cve for cve, added in kev.items()
        if added and (now.date() - dt.date.fromisoformat(added)).days <= args.kev_recent_days
    }

    # NVD: 直近に公開・更新された Critical（v3/v4）
    start = now - dt.timedelta(hours=args.lookback_hours)
    window = {"lastModStartDate": nvd_iso(start), "lastModEndDate": nvd_iso(now)}
    cves: dict[str, dict[str, Any]] = {}
    for severity_key in ("cvssV3Severity", "cvssV4Severity"):
        for item in fetch_nvd(session, {**window, severity_key: "CRITICAL"}):
            cves[item["id"].upper()] = item
        time.sleep(1 if os.environ.get("NVD_API_KEY") else 7)

    # KEVに最近追加されたCVEは、NVDの更新窓に入っていなくても見る
    for cve_id in sorted(kev_recent - set(cves)):
        items = fetch_nvd(session, {"cveId": cve_id})
        if items:
            cves[cve_id] = items[0]
        time.sleep(1 if os.environ.get("NVD_API_KEY") else 7)

    already = known_cves(
        root,
        [data_dir / "news_ledger.csv", data_dir / "news_candidates.csv", queue_path],
        project / "articles",
    )
    vendors = load_vendors(data_dir / "urgent_vendors.txt")
    skipped_unpopular: list[str] = []
    token = reddit_token(session)
    reddit_failed = False
    added = 0

    for cve_id, cve in sorted(cves.items()):
        if cve_id in already:
            continue
        published = dt.datetime.fromisoformat(cve["published"].replace("Z", "")).replace(tzinfo=UTC)
        in_kev = cve_id in kev
        fresh = (now - published).days <= args.max_age_days
        if not fresh and cve_id not in kev_recent:
            continue
        score, version, source = pick_cvss(cve.get("metrics", {}))
        if score is None or score < 9.0:
            continue
        products = cpe_products(cve)
        summary = english_summary(cve)
        hit_word = popular_match(products, summary, vendors)
        if not hit_word:
            skipped_unpopular.append(cve_id)
            continue

        hits = 0
        if score < 9.5 and not in_kev:
            got = reddit_hits(session, cve_id, token)
            if got is None:
                reddit_failed = True
            else:
                hits = got
            time.sleep(2)

        reason = decide(score, in_kev, hits, args.reddit_min)
        if not reason:
            continue

        queue.append({
            "検知日時JST": now.astimezone(JST).strftime("%Y-%m-%d %H:%M"),
            "CVE": cve_id,
            "CVSS": f"{score:.1f}",
            "CVSS版": version,
            "評価元": source,
            "判定理由": reason,
            "KEV追加日": kev.get(cve_id, ""),
            "Reddit件数": str(hits) if hits else "",
            "公表日": published.astimezone(JST).strftime("%Y-%m-%d"),
            "製品": "、".join(products[:3]) or f"（説明文で判定: {hit_word}）",
            "概要": summary,
            "NVD_URL": f"https://nvd.nist.gov/vuln/detail/{cve_id}",
            "状態": "未処理",
            "記事No": "",
            "備考": "",
        })
        already.add(cve_id)
        added += 1
        changed = True
        print(f"追加: {cve_id} CVSS {score:.1f}（{source}） {reason}")

    if reddit_failed:
        print("::warning title=Reddit取得不可::Redditの検索結果を取れなかったCVEがあります。"
              "シークレット REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET を設定すると安定します")

    if skipped_unpopular:
        print(f"普及製品の判定リストに当たらず見送り: {len(skipped_unpopular)} 件 " + " ".join(skipped_unpopular[:30]))
    print(f"NVD候補 {len(cves)} 件、KEV直近追加 {len(kev_recent)} 件、キュー追加 {added} 件")
    if changed and not args.dry_run:
        write_queue(queue_path, queue)
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as handle:
            handle.write(f"added={added}\nchanged={'true' if changed else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
