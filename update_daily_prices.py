import os
import sys
import json
import re
from datetime import datetime, timedelta, timezone
import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))

# みんかぶ投信の正しいファンドコード
FUNDS = {
    "hifumi": "9C31108A",       # ひふみ投信
    "saison": "96311073",       # セゾン・グローバルバランスファンド
    "rakuten_vti": "9I312179",   # 楽天・全米株式インデックス・ファンド（楽天・ＶＴＩ）
    "ishares": "4831C139"       # ｉシェアーズ 米国株式（Ｓ＆Ｐ５００）インデックス・ファンド
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

def get_latest_price(code):
    url = f"https://itf.minkabu.jp/fund/{code}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        r.raise_for_status()
    except Exception as e:
        raise RuntimeError(f"接続エラー ({url}): {str(e)}")

    soup = BeautifulSoup(r.text, "html.parser")
    page_text = soup.get_text(" ", strip=True)

    # 1. 基準価額（price）の抽出（metaタグ優先）
    price = None
    meta_desc = soup.find("meta", attrs={"name": "description"}) or soup.find("meta", attrs={"property": "og:description"})
    if meta_desc and meta_desc.get("content"):
        m = re.search(r'基準価額\s*([0-9,.]+)\s*円', meta_desc["content"])
        if m:
            price = int(float(m.group(1).replace(",", "")))

    if not price:
        m = re.search(r'基準価額\s*(?:\d{1,2}/\d{1,2})?\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{4,})\s*円', page_text)
        if m:
            price = int(m.group(1).replace(",", ""))

    # 2. 基準日（date）の抽出（metaタグ優先）
    date_val = None
    meta_time = soup.find("meta", attrs={"property": "og:update_time"})
    if meta_time and meta_time.get("content"):
        m = re.search(r'(\d{4})-(\d{2})-(\d{2})', meta_time["content"])
        if m:
            date_val = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"

    if not date_val:
        m = re.search(r'基準価額\s*(\d{1,2})/(\d{1,2})', page_text)
        if m:
            today_jst = datetime.now(JST).date()
            y = today_jst.year
            candidate = f"{y:04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
            # 1月に前年12月の基準価額を読む場合など、未来日になったら前年として扱う
            if candidate > today_jst.isoformat():
                candidate = f"{y - 1:04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
            date_val = candidate

    # 3. 前日比の抽出（日付と価格のどちらが先行しているかの判定に使う）
    day_change = None
    m = re.search(r'前日比\s*([+-]?[0-9,.]+)', meta_desc["content"] if meta_desc and meta_desc.get("content") else page_text)
    if m:
        day_change = int(float(m.group(1).replace(",", "")))

    if price and date_val:
        return date_val, price, day_change

    raise RuntimeError(f"みんかぶ ({url}) から基準価額または日付を抽出できませんでした (price={price}, date={date_val})")

def last_recorded(database, key):
    """その銘柄が最後に記録されている (日付, 価格) を返す。なければ (None, None)。"""
    dates = [d for d in database if key in database[d]]
    if not dates:
        return None, None
    last_date = max(dates)
    return last_date, database[last_date][key]


def apply_fetched(database, fetched):
    """
    銘柄ごとに基準日を管理して反映する。
    fetched: {銘柄キー: (基準日, 基準価額, 前日比)}
    実際に更新された銘柄だけ、その銘柄の基準日の記録として書く。
    戻り値: 変更内容の説明リスト（変更がなければ空）
    """
    changes = []
    for key, fetched_item in fetched.items():
        date_str, price = fetched_item[0], fetched_item[1]
        day_change = fetched_item[2] if len(fetched_item) > 2 else None
        last_date, last_price = last_recorded(database, key)
        if (last_date is not None and date_str > last_date and price == last_price
                and day_change not in (None, 0)):
            # 基準日だけ先に進み、価格は前日のまま（取得元の切り替え途中）。
            # 本当に同額なら前日比は0になるので、これは未更新として記録しない。
            print(f"  --> {key}: 基準日 {date_str} だが価格は前日（{last_date}）のままのため、更新なしとして扱います。")
        elif (last_date is not None and date_str == last_date and price != last_price
                and day_change is not None and price - day_change == last_price):
            # 価格は翌営業日分に進んでいるのに基準日が古いまま（取得元の切り替え途中）。
            # 同じ日付の訂正として上書きすると前日の記録が壊れるので、記録しない。
            # 次の巡回で基準日が進めば、その日付の記録として入る。
            print(f"  --> {key}: 価格は新しいが基準日 {date_str} が古いままのため、記録を見送ります。")
        elif last_date is None or date_str > last_date:
            # その銘柄の基準日が進んだ＝実際に更新された。価格が同額でも新しい基準日として記録する
            database.setdefault(date_str, {})[key] = price
            changes.append(f"{key}: {last_date or '記録なし'} -> {date_str}（{price:,}円）")
        elif date_str == last_date and price != last_price:
            # 同じ基準日で価格が違う＝訂正として上書きする
            database[date_str][key] = price
            changes.append(f"{key}: {date_str} の価格を訂正 {last_price:,}円 -> {price:,}円")
        elif date_str < last_date:
            # 取得元が記録済みより古い。その銘柄はまだ更新されていないので触らない
            print(f"  --> {key}: 取得した基準日 {date_str} は記録済み {last_date} より古いため、更新なしとして扱います。")
        else:
            print(f"  --> {key}: 基準日 {date_str}・価格とも記録済みと一致。更新なし。")
    return changes


def main():
    db_file = 'prices_daily.json'

    if os.path.exists(db_file):
        try:
            with open(db_file, 'r', encoding='utf-8') as f:
                database = json.load(f)
        except Exception as e:
            print(f"警告: 既存の {db_file} が破損している可能性があるため、新規作成します。: {e}")
            database = {}
    else:
        database = {}

    print("--- 各投資信託の最新価格情報の自動取得を開始します ---")

    fetched = {}
    for key, code in FUNDS.items():
        try:
            date_str, price, day_change = get_latest_price(code)
            fetched[key] = (date_str, price, day_change)
            print(f"取得成功: {key} -> {price:,}円 (基準日: {date_str})")
        except Exception as e:
            print(f"【エラー】{key} の取得中にエラーが発生しました: {str(e)}", file=sys.stderr)
            sys.exit(1)

    changes = apply_fetched(database, fetched)
    if not changes:
        print("  --> 実際に更新された銘柄はありません。記録はそのままにします。")
        sys.exit(0)

    sorted_database = dict(sorted(database.items()))
    with open(db_file, 'w', encoding='utf-8') as f:
        json.dump(sorted_database, f, indent=2, ensure_ascii=False)

    for c in changes:
        print(f"  --> 【更新】{c}")
    print(f"  --> 【成功】更新された銘柄だけを {db_file} に保存しました。")
    sys.exit(0)

if __name__ == '__main__':
    main()