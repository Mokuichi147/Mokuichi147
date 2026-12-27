#!/usr/bin/env python3
"""公開されている活動を集計し、READMEのカード（活動と言語）を作り直す。

使い方: python3 scripts/update_cards.py （認証済みの gh コマンドが必要）
"""

import json
import subprocess
import time
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path

LOGIN = "mokuichi147"
ASSETS = Path(__file__).resolve().parent.parent / "assets"
STAR_DATES = ASSETS / "stars.json"
JST = timezone(timedelta(hours=9))

PERIODS = 12  # 直近1年を何等分して波形にするか
DOWNLOAD_DAYS, DOWNLOAD_PERIODS = 90, 10  # crates.io で日別に取得できるのは直近90日まで
PYPI_PACKAGES = ["nuizu", "user-permission"]  # PyPI は持ち主から一覧を取得できないので、公開したらここに足す
MAX_YEARS = 8
MAX_LANGUAGES = 4

# 非公開リポジトリを含めないよう privacy: PUBLIC を必ず指定する。
# 100件を超えても新しいものが漏れないよう、最後のページまで取得する。
REPOSITORIES_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    repositories(
      first: 100, after: $cursor, privacy: PUBLIC, isFork: false,
      ownerAffiliations: OWNER, orderBy: {field: CREATED_AT, direction: ASC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name createdAt stargazerCount primaryLanguage { name color }
        releases(first: 100, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { publishedAt isDraft } }
      }
    }
  }
}
"""

# 2枚で共通の寸法。横に並べると1枚の絵に見えるよう、高さとタイルの間隔をそろえる。
WIDTH, HEIGHT, GAP, RADIUS = 416, 252, 6, 10

THEMES = {
    "light": {"text": "#1f2328", "muted": "#59636e", "tile": "#f6f8fa", "line": "#d1d9e0", "accent": "#0f9d7a"},
    "dark": {"text": "#f0f6fc", "muted": "#9198a1", "tile": "#151b23", "line": "#2a313c", "accent": "#42d6b5"},
}
OTHER_COLOR = "#818b98"
# GitHubの公式色は Python と TypeScript がほぼ同じ青なので、よく使う言語は見分けやすい色にする。
# ここにない言語は公式色を使う。
LANGUAGE_COLORS = {"Rust": "#e8613a", "Python": "#e0a31a", "TypeScript": "#3a9ad9", "C#": "#8a4fd6"}


def gh(*arguments):
    return subprocess.run(["gh", "api", *arguments], check=True, stdout=subprocess.PIPE, text=True).stdout


def graphql(query, **variables):
    fields = [part for key, value in variables.items() if value for part in ("-f", f"{key}={value}")]
    return json.loads(gh("graphql", "-f", f"query={query}", *fields))["data"]


def parse_time(timestamp):
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(JST)


def fetch_repositories():
    repositories, cursor = [], None
    while True:
        page = graphql(REPOSITORIES_QUERY, login=LOGIN, cursor=cursor)["user"]["repositories"]
        repositories += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return repositories
        cursor = page["pageInfo"]["endCursor"]


def split_days(today, days, count):
    """昨日までの days 日間を count 等分した [(開始, 終了)] を返す。"""
    edges = [today - timedelta(days=round(days * (count - i) / count)) for i in range(count + 1)]
    return [(start, end - timedelta(seconds=1)) for start, end in zip(edges, edges[1:])]


def fetch_json(url, attempts=3):
    request = urllib.request.Request(url, headers={"User-Agent": "profile-cards"})
    for attempt in range(1, attempts + 1):
        time.sleep(1)  # crates.io は1秒に1回まで
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except OSError:
            if attempt == attempts:
                raise
            time.sleep(15 * attempt)


def fetch_downloads(today):
    """crates.io と PyPI の直近のダウンロード数を、期間ごとに合計して返す。

    naui-core のような部品のクレートは、本体と一緒に取得されて二重に数えてしまうので除く。
    """
    user = fetch_json(f"https://crates.io/api/v1/users/{LOGIN}")["user"]["id"]
    crates = [crate["id"] for crate in fetch_json(f"https://crates.io/api/v1/crates?user_id={user}&per_page=100")["crates"]]
    daily = Counter()
    for crate in crates:
        if not any(crate.startswith(f"{other}-") for other in crates):
            data = fetch_json(f"https://crates.io/api/v1/crates/{crate}/downloads")
            for row in data["version_downloads"] + data["meta"]["extra_downloads"]:
                daily[row["date"]] += row["downloads"]
    for package in PYPI_PACKAGES:
        for row in fetch_json(f"https://pypistats.org/api/packages/{package}/overall?mirrors=false")["data"]:
            daily[row["date"]] += row["downloads"]
    return [
        sum(count for date, count in daily.items() if str(start.date()) <= date <= str(end.date()))
        for start, end in split_days(today, DOWNLOAD_DAYS, DOWNLOAD_PERIODS)
    ]


def update_star_dates(repositories, today):
    """スターが付いた日の記録を今の件数に合わせて更新し、日付の一覧を返す。

    Actions の権限では件数しか取得できない（日時は 403 になる）ので、
    前回から増えた分を昨日の日付で書き足し、減った分は新しい方から消す。
    """
    total = sum(repository["stargazerCount"] for repository in repositories)
    dates = json.loads(STAR_DATES.read_text())[:total]
    dates += [(today - timedelta(days=1)).date().isoformat()] * (total - len(dates))
    STAR_DATES.write_text(json.dumps(dates, indent=2) + "\n")
    return dates


def fetch_activity(repositories, today):
    """[(項目名, 期間の表示, [期間ごとの件数])] を返す。Downloads 以外は直近1年を PERIODS 等分したもの。

    公開リポジトリの分だけを数えるので、手元で実行しても Actions でも同じ結果になる。
    """
    periods = split_days(today, 365, PERIODS)

    collections, searches = [], []
    for i, (start, end) in enumerate(periods):
        collections.append(
            f'c{i}: contributionsCollection(from: "{start.isoformat()}", to: "{end.isoformat()}") {{'
            " commitContributionsByRepository(maxRepositories: 100) {"
            " repository { isPrivate } contributions { totalCount } } }"
        )
        condition = f"author:{LOGIN} is:public type:pr created:{start.isoformat()}..{end.isoformat()}"
        searches.append(f'pr{i}: search(type: ISSUE, query: "{condition}") {{ issueCount }}')
    data = graphql(f'{{ user(login: "{LOGIN}") {{ {" ".join(collections)} }} {" ".join(searches)} }}')

    commits = [
        sum(
            item["contributions"]["totalCount"]
            for item in data["user"][f"c{i}"]["commitContributionsByRepository"]
            if not item["repository"]["isPrivate"]
        )
        for i in range(PERIODS)
    ]
    pull_requests = [data[f"pr{i}"]["issueCount"] for i in range(PERIODS)]
    breakdown = f"{sum(commits):,} commits + {sum(pull_requests):,} PRs"
    starred = update_star_dates(repositories, today)
    released = [
        parse_time(release["publishedAt"])
        for repository in repositories
        for release in repository["releases"]["nodes"]
        if not release["isDraft"]
    ]
    return [
        ("Activity", f"Last 12 months\n{breakdown}", [sum(pair) for pair in zip(commits, pull_requests)]),
        ("Releases", "", [sum(start <= moment <= end for moment in released) for start, end in periods]),
        ("Downloads", f"{DOWNLOAD_DAYS}d", fetch_downloads(today)),
        ("Stars", "", [sum(str(start.date()) <= date <= str(end.date()) for date in starred) for start, end in periods]),
    ]


def count_languages(repositories, today):
    """(年のリスト, [(言語名, 色, {年: 件数})]) を、最近よく使う言語の順に返す。"""
    first_year = min(parse_time(r["createdAt"]).year for r in repositories)
    years = list(range(max(first_year, today.year - MAX_YEARS + 1), today.year + 1))

    counts, colors = {}, {}
    for repository in repositories:
        year = parse_time(repository["createdAt"]).year
        # プロフィール用のこのリポジトリ自体は数えない
        if year in years and repository["name"].lower() != LOGIN:
            language = repository["primaryLanguage"] or {"name": "Other", "color": None}
            counts.setdefault(language["name"], Counter())[year] += 1
            colors[language["name"]] = LANGUAGE_COLORS.get(language["name"]) or language["color"] or OTHER_COLOR

    def recent_first(name):
        c = counts[name]
        return (-(c[today.year] + c[today.year - 1]), -c.total(), name)

    named = sorted((name for name in counts if name != "Other"), key=recent_first)
    languages = [(name, colors[name], counts[name]) for name in named[:MAX_LANGUAGES]]
    other = sum((counts[name] for name in named[MAX_LANGUAGES:]), counts.get("Other", Counter()))
    if other:
        languages.append(("Other", OTHER_COLOR, other))
    return years, languages


def text(x, y, content, style, anchor="start"):
    return f'<text x="{x:g}" y="{y:g}" class="{style}" text-anchor="{anchor}">{escape(str(content))}</text>'


def tile(x, y, width, height, theme):
    return (
        f'<rect x="{x + 0.5:g}" y="{y + 0.5:g}" width="{width - 1:g}" height="{height - 1:g}" rx="{RADIUS}" '
        f'fill="{theme["tile"]}" stroke="{theme["line"]}"/>'
    )


def wave(name, values, x, y, width, height, theme):
    """タイルの下端に沿う波形。値が0の期間は下端に、最大の期間は上端に来る。"""
    top = max(values) or 1
    points = [
        (x + width * i / (len(values) - 1), y + height - 3 - (height - 5) * value / top)
        for i, value in enumerate(values)
    ]
    line = f"M{points[0][0]:.1f} {points[0][1]:.1f}"
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        middle = (x0 + x1) / 2
        line += f"C{middle:.1f} {y0:.1f} {middle:.1f} {y1:.1f} {x1:.1f} {y1:.1f}"
    bottom = y + height
    return (
        f'<g clip-path="url(#{name})"><path d="{line}V{bottom:g}H{x:g}Z" fill="url(#fade)"/>'
        f'<path d="{line}" fill="none" stroke="{theme["accent"]}" stroke-width="2"/></g>'
    )


def clip(name, x, y, width, height):
    return (
        f'<clipPath id="{name}"><rect x="{x + 1:g}" y="{y + 1:g}" width="{width - 2:g}" height="{height - 2:g}" '
        f'rx="{RADIUS - 1}"/></clipPath>'
    )


def svg(label, definitions, body, theme):
    return f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {WIDTH} {HEIGHT}" width="{WIDTH}" height="{HEIGHT}" role="img" aria-label="{escape(label)}">
<style>
text{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif;fill:{theme["text"]}}}
.hero{{font-size:42px;font-weight:600;letter-spacing:-1px}}
.number{{font-size:26px;font-weight:600;letter-spacing:-.5px}}
.label{{font-size:13px;font-weight:600}}
.small{{font-size:12px;fill:{theme["muted"]}}}
</style>
<defs>{definitions}</defs>
{chr(10).join(body)}
</svg>
"""


def render_activity(activity, theme):
    (hero_name, hero_note, hero_values), *others = activity
    total_width = WIDTH - 2  # 右隣の画像との間は、行内の空白（約4px）と合わせて GAP になる
    hero_height = 150
    small_y, small_height = hero_height + GAP, HEIGHT - hero_height - GAP
    small_width = (total_width - GAP * (len(others) - 1)) / len(others)

    definitions = (
        f'<linearGradient id="fade" x1="0" y1="0" x2="0" y2="1"><stop stop-color="{theme["accent"]}" '
        f'stop-opacity=".38"/><stop offset="1" stop-color="{theme["accent"]}" stop-opacity=".03"/></linearGradient>'
        + clip("t0", 0, 0, total_width, hero_height)
    )
    body = [
        tile(0, 0, total_width, hero_height, theme),
        wave("t0", hero_values, 0, 84, total_width, hero_height - 84, theme),
        text(18, 29, hero_name, "label"),
        *(text(total_width - 18, 29 + 17 * i, line, "small", "end") for i, line in enumerate(hero_note.split("\n"))),
        text(17, 74, f"{sum(hero_values):,}", "hero"),
    ]
    for i, (name, note, values) in enumerate(others):
        x = (small_width + GAP) * i
        definitions += clip(f"t{i + 1}", x, small_y, small_width, small_height)
        body += [
            tile(x, small_y, small_width, small_height, theme),
            wave(f"t{i + 1}", values, x, small_y + 60, small_width, small_height - 60, theme),
            text(x + 14, small_y + 24, name, "label"),
            text(x + small_width - 12, small_y + 24, note, "small", "end"),
            text(x + 14, small_y + 51, f"{sum(values):,}", "number"),
        ]
    summary = ", ".join(f"{name} {sum(values):,}" + (f" ({note.replace(chr(10), ', ')})" if note else "") for name, note, values in activity)
    return svg(f"Public activity: {summary}", definitions, body, theme)


def render_languages(years, languages, theme):
    left, right, top, bottom, per_line = 18, WIDTH - 18, 90, HEIGHT - 58, 3
    column = (right - left) / len(years)
    most = max(sum(counts[year] for _, _, counts in languages) for year in years)
    step = min(14, (bottom - top) / -(-most // per_line))
    square = step - 2

    body = [
        tile(0, 0, WIDTH, HEIGHT, theme),
        text(left, 29, "Most used language", "label"),
        text(right, 29, "Repositories by year", "small", "end"),
        text(left - 1, 74, languages[0][0], "hero"),
    ]
    for index, year in enumerate(years):
        x = left + column * index + (column - per_line * step + 2) / 2
        colors = [color for _, color, counts in languages for _ in range(counts[year])]
        for n, color in enumerate(colors):
            body.append(
                f'<rect x="{x + n % per_line * step:.1f}" y="{bottom - (n // per_line + 1) * step + 2:.1f}" '
                f'width="{square:.1f}" height="{square:.1f}" rx="{square / 4:.1f}" fill="{color}"/>'
            )
        body.append(text(left + column * (index + 0.5), bottom + 18, year, "small", "middle"))

    # 凡例は文字幅を概算して等間隔に並べ、収まらないときは全体を縮める
    labels = [f"{name} {counts.total()}" for name, _, counts in languages]
    widths = [15 + 12 * sum(0.3 if c in " .,iIljtfr1" else 0.65 for c in label) for label in labels]
    space = max(10, min(17, (right - left - sum(widths)) / max(1, len(labels) - 1)))
    scale = min(1, (right - left) / (sum(widths) + space * (len(labels) - 1)))
    body.append(f'<g transform="translate({left} {HEIGHT - 20}) scale({scale:.3f})">')
    x = 0
    for label, width, (_, color, _) in zip(labels, widths, languages):
        body.append(f'<rect x="{x:.1f}" y="-5" width="10" height="10" rx="2.5" fill="{color}"/>')
        body.append(text(round(x + 15, 1), 4, label, "small"))
        x += width + space
    body.append("</g>")

    summary = ", ".join(f"{name} {counts.total()}" for name, _, counts in languages)
    return svg(f"Public repositories by language: {summary}", "", body, theme)


def main():
    today = datetime.now(JST).replace(hour=0, minute=0, second=0, microsecond=0)
    repositories = fetch_repositories()
    activity = fetch_activity(repositories, today)
    years, languages = count_languages(repositories, today)
    ASSETS.mkdir(exist_ok=True)
    for name, theme in THEMES.items():
        (ASSETS / f"activity-{name}.svg").write_text(render_activity(activity, theme), encoding="utf-8")
        (ASSETS / f"languages-{name}.svg").write_text(render_languages(years, languages, theme), encoding="utf-8")


if __name__ == "__main__":
    main()
