import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

# 連鎖的に発生するノイズ（真因ではないログ）の除外パターン
NOISE_PATTERNS = (
    "Resource creation cancelled",
    "Resource update cancelled",
    "Resource deletion cancelled",
    "The following resource(s) failed to create",
    "The following resource(s) failed to update",
    "The following resource(s) failed to delete",
    "The following resource(s) failed to rollback",
)

# 初学者がよく踏むエラーの簡易日本語ヒント辞書（上から順に判定）
HINT_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("CAPABILITY_NAMED_IAM", "CAPABILITY_IAM"),
        "IAMリソース作成の承認不足です。deployコマンドに `--capabilities CAPABILITY_NAMED_IAM` を追加してください。",
    ),
    (
        ("is not authorized to perform", "AccessDenied"),
        "IAM権限が不足しています。実行中のユーザー／ロールに必要な権限があるか確認してください。",
    ),
    (
        ("already exists", "AlreadyExists"),
        "同じ名前のリソースが既に存在します。名前を変えるか、既存リソースを削除してください。",
    ),
    (
        ("uppercase characters", "must satisfy regular expression", "Invalid bucket name"),
        "命名規則違反です（S3の大文字禁止、使用不可記号、文字数制限などを確認してください）。",
    ),
    (
        ("Encountered unsupported property", "Property validation failure", "Value of property"),
        "テンプレートの記述ミスです。プロパティ名のタイポ、インデント、型（文字列/リスト等）を確認してください。",
    ),
    (
        ("is not empty", "has dependent object", "DependencyViolation", "in use"),
        "削除エラーです。中にファイルが残っている（S3等）か、別リソースから参照されています。",
    ),
    (
        ("does not exist", "not found", "NotFound"),
        "参照先が見つかりません。指定したID・名前・リージョンに誤りがないか確認してください。",
    ),
    (
        ("LimitExceeded", "maximum number", "Quota"),
        "AWSの上限（クォータ）に達しています。不要なリソース（VPCやEIP等）を削除してください。",
    ),
)

DEFAULT_HINT = "辞書にないエラーです。英文の後半（具体的な理由）を確認するか、このログをそのままAIに貼って確認してください。"

FAILED_STATUSES = {"CREATE_FAILED", "UPDATE_FAILED", "DELETE_FAILED", "IMPORT_FAILED"}
SUCCESS_STACK_STATUSES = {"CREATE_COMPLETE", "UPDATE_COMPLETE"}

JST = timezone(timedelta(hours=9))
LOG_DIR = Path("logs")
MD_PATH = LOG_DIR / "cfn_errors.md"
JSONL_PATH = LOG_DIR / "cfn_errors.jsonl"


def mask_account_id(text: str) -> str:
    """12桁のAWSアカウントIDを xxxx にマスクする"""
    return re.sub(r"(?<!\d)\d{12}(?!\d)", "xxxx", text)


def is_noise(reason: str) -> bool:
    return any(pattern in reason for pattern in NOISE_PATTERNS)


def get_japanese_hint(reason: str) -> str:
    """エラー文から簡易辞書で日本語の1行ヒントを返す"""
    reason_lower = reason.lower()
    for keywords, hint in HINT_RULES:
        if any(kw.lower() in reason_lower for kw in keywords):
            return hint
    return DEFAULT_HINT


def load_records(jsonl_path: Path) -> list[dict]:
    if not jsonl_path.exists():
        return []
    records = []
    with jsonl_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return records


def save_records(jsonl_path: Path, records: list[dict]) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with jsonl_path.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def format_duration(start_str: str, end_dt: datetime) -> str:
    """失敗時刻と解決時刻の差分を '14分' や '1時間20分' の形式で返す"""
    start_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M:%S").replace(tzinfo=JST)
    total_minutes = max(1, int((end_dt - start_dt).total_seconds() // 60))
    hours, minutes = divmod(total_minutes, 60)
    return f"{hours}時間{minutes}分" if hours else f"{minutes}分"


def get_stack_status(cfn, stack_name: str) -> str:
    try:
        res = cfn.describe_stacks(StackName=stack_name)
        return res["Stacks"][0]["StackStatus"]
    except (ClientError, BotoCoreError) as e:
        print(f"[ERROR] スタック情報の取得に失敗しました: {e}", file=sys.stderr)
        sys.exit(1)


def handle_success(stack_name: str, stack_status: str, fix_memo: str | None) -> None:
    """スタック成功時に未解決エラーを解決済みに更新し、成功ログを追記する"""
    records = load_records(JSONL_PATH)
    open_records = [
        r for r in records if r.get("StackName") == stack_name and r.get("State") == "OPEN"
    ]

    if not open_records:
        print(f"✅ スタック '{stack_name}' は {stack_status} です（未解決の失敗ログはありません）。")
        return

    if not fix_memo:
        fix_memo = input("解決の決め手（1行メモ / 空Enterでスキップ）: ").strip() or "（メモなし）"

    now_jst = datetime.now(JST)
    now_str = now_jst.strftime("%Y-%m-%d %H:%M:%S")
    resolved_lines = []

    for rec in open_records:
        duration = format_duration(rec["Timestamp"], now_jst)
        rec["State"] = "RESOLVED"
        rec["ResolvedAt"] = now_str
        rec["Duration"] = duration
        rec["FixMemo"] = fix_memo
        resolved_lines.append(
            f"- `{rec['ResourceType']} ({rec['LogicalResourceId']})` : 解決まで **{duration}**"
        )

    save_records(JSONL_PATH, records)

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with MD_PATH.open("a", encoding="utf-8") as md_f:
        md_f.write(
            f"## [{now_str}] ✅ 解決済み | Stack: {stack_name} ({stack_status})\n"
            f"- **解決したエラー ({len(open_records)}件):**\n"
            + "\n".join(f"  {line}" for line in resolved_lines)
            + f"\n- **解決の決め手（成功ログ）:** {fix_memo}\n\n---\n\n"
        )

    print(f"\n🎉 {len(open_records)}件のエラーを「✅ 解決済み」に更新しました！")
    for line in resolved_lines:
        print(f"  {line}")
    print(f"  メモ: {fix_memo}")


def handle_failure(cfn, stack_name: str, limit: int) -> None:
    """失敗イベントから真因だけを抽出し、日本語ヒント付きで未解決として記録する"""
    try:
        response = cfn.describe_stack_events(StackName=stack_name)
    except (ClientError, BotoCoreError) as e:
        print(f"[ERROR] イベント取得に失敗しました: {e}", file=sys.stderr)
        sys.exit(1)

    events = response.get("StackEvents", [])[:limit]
    root_causes = []

    for ev in events:
        status = ev.get("ResourceStatus", "")
        reason = ev.get("ResourceStatusReason", "")
        if status not in FAILED_STATUSES or not reason or is_noise(reason):
            continue

        ts_jst = ev["Timestamp"].astimezone(JST).strftime("%Y-%m-%d %H:%M:%S")
        masked_reason = mask_account_id(reason)
        root_causes.append(
            {
                "EventId": ev["EventId"],
                "Timestamp": ts_jst,
                "StackName": stack_name,
                "ResourceType": ev.get("ResourceType", "Unknown"),
                "LogicalResourceId": ev.get("LogicalResourceId", "Unknown"),
                "Status": status,
                "StatusReason": masked_reason,
                "Hint": get_japanese_hint(masked_reason),
                "State": "OPEN",
            }
        )

    root_causes.reverse()
    if not root_causes:
        print(f"スタック '{stack_name}' に真因となる失敗イベントは見つかりませんでした。")
        return

    records = load_records(JSONL_PATH)
    recorded_ids = {r.get("EventId") for r in records}
    new_events = [ev for ev in root_causes if ev["EventId"] not in recorded_ids]

    print(f"\n=== 真因ログ抽出結果 ({len(root_causes)}件) ===")
    for i, ev in enumerate(root_causes, 1):
        print(f"\n[{i}] {ev['Timestamp']} | {ev['ResourceType']} ({ev['LogicalResourceId']})")
        print(f"    Status : {ev['Status']}")
        print(f"    Reason : {ev['StatusReason']}")
        print(f"    💡 ヒント: {ev['Hint']}")

    if new_events:
        records.extend(new_events)
        save_records(JSONL_PATH, records)
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with MD_PATH.open("a", encoding="utf-8") as md_f:
            for ev in new_events:
                md_f.write(
                    f"## [{ev['Timestamp']}] ❌ 未解決 | {ev['ResourceType']} ({ev['LogicalResourceId']})\n"
                    f"- **Status:** `{ev['Status']}`\n"
                    f"- **Stack:** `{ev['StackName']}`\n"
                    f"- **StatusReason:** `{ev['StatusReason']}`\n"
                    f"- **💡 ヒント:** {ev['Hint']}\n\n"
                    f"### 復習メモ（手動またはAIで補完）\n"
                    f"- **根本原因:** \n"
                    f"- **SAAでの論点:** \n\n---\n\n"
                )

    print(f"\n=> 新規記録: {len(new_events)}件 (保存先: {MD_PATH}, {JSONL_PATH})")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="CFnの失敗ログ抽出（日本語ヒント付き）と解決時の成功ログをセットで記録するCLI"
    )
    parser.add_argument("-s", "--stack", required=True, help="対象のCFnスタック名")
    parser.add_argument("-p", "--profile", default=None, help="AWS CLIプロファイル名")
    parser.add_argument("-r", "--region", default=None, help="AWSリージョン")
    parser.add_argument("-m", "--memo", default=None, help="解決時の1行メモ（成功時のみ使用）")
    parser.add_argument("--limit", type=int, default=50, help="確認する直近イベント数")
    args = parser.parse_args()

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    cfn = session.client("cloudformation")

    stack_status = get_stack_status(cfn, args.stack)
    if stack_status in SUCCESS_STACK_STATUSES:
        handle_success(args.stack, stack_status, args.memo)
    else:
        handle_failure(cfn, args.stack, args.limit)


if __name__ == "__main__":
    main()