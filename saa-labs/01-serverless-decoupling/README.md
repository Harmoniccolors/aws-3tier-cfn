# 01 - Serverless Decoupling (EventBridge + SQS/DLQ + Lambda)

AWS SAA（Solutions Architect - Associate）の頻出領域である「弾力性・疎結合」を、CloudFormationによるIaC構築と実機検証で確認するためのラボです。  
正常処理だけでなく、**意図的なエラー発生 → リトライ → DLQ退避 → バグ修正後のDLQ Redrive（再処理）によるデータ欠損ゼロでの復旧** までを1ファイルで検証できます。

- **検証記事（Zenn）**: [EventBridge + SQS(DLQ) + Lambda の疎結合をCFnで構築し、Redrive復旧まで検証]([Zenn記事URL])
- **リージョン**: `ap-northeast-1`（東京）
- **コスト**: AWS無期限無料枠（Always Free）内で完結（検証後のスタック削除で課金ゼロ）

---

## アーキテクチャ

```text
[EventBridge Rule] (カスタムイベント駆動)
        │ (SQS QueuePolicy: aws:SourceArnで送信元を制限)
        ▼
[SQS Main Queue] ──(3回失敗 / maxReceiveCount: 3)──▶ [SQS DLQ (保持14日)]
        │ (Event Source Mapping / BatchSize: 1)
        ▼
[Lambda (Python 3.12 / ARM64)] ──▶ [CloudWatch Logs (保持7日)]
```

---

## 設計ポイント（SAA・実務視点）

| 項目 | 設定値 | 設計理由 |
| :--- | :--- | :--- |
| **可視性タイムアウト** | `60秒`（Lambda 10秒 × 6） | 処理中に別Lambdaが同じメッセージを重複取得するのを防ぐベストプラクティス（Lambdaタイムアウトの6倍以上）。 |
| **ロングポーリング** | `ReceiveMessageWaitTimeSeconds: 20` | 空ポーリングを減らし、SQSリクエスト数を削減（コスト最適化）。 |
| **DLQ / リトライ上限** | `maxReceiveCount: 3` / 保持14日 | 処理不能な「毒メッセージ」の無限ループを防ぎ、原因調査の猶予を確保。 |
| **最小権限・セキュリティ** | `aws:SourceArn` 指定 / IAMロールのARN絞り込み | Confused Deputy対策。マネージドポリシーに頼らず対象キュー・ロググループのみ許可。 |
| **暗号化** | `SqsManagedSseEnabled: true` | 追加コストなしでSQSマネージド暗号化（SSE-SQS）を有効化。 |
| **コスト・放置対策** | ARM64 / Logs保持7日 / カスタムイベント駆動 | スケジュール実行を避けて放置コストをゼロにし、ログの無制限蓄積を防止。 |

---

## 検証手順

### 1. デプロイ（正常系モード）

```bash
aws cloudformation deploy \
  --template-file saa-labs/01-serverless-decoupling/serverless-decoupling.yml \
  --stack-name aws-study-decoupling \
  --capabilities CAPABILITY_NAMED_IAM
```

### 2. 正常系テスト（イベント疎通の確認）

```bash
aws events put-events --entries '[
  {
    "Source": "custom.decoupling.test",
    "DetailType": "OrderCreated",
    "Detail": "{\"orderId\": \"1001\", \"status\": \"ok\"}"
  }
]'
```

CloudWatch Logsで正常終了を確認します。

```bash
aws logs tail /aws/lambda/aws-study-decoupling-worker --since 5m
```

### 3. 異常系テスト（3回リトライ → DLQ退避）

`ForceError=true` でスタックを更新し、意図的に例外を発生させます。

```bash
aws cloudformation deploy \
  --template-file saa-labs/01-serverless-decoupling/serverless-decoupling.yml \
  --stack-name aws-study-decoupling \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides ForceError=true
```

テストイベントを再送し、約2〜3分待機します（`VisibilityTimeout: 60` 秒 × 3回リトライ）。

```bash
aws events put-events --entries '[
  {
    "Source": "custom.decoupling.test",
    "DetailType": "OrderCreated",
    "Detail": "{\"orderId\": \"1002\", \"status\": \"error-test\"}"
  }
]'
```

- CloudWatch Logsで `RuntimeError` が計3回出力されること。
- SQSコンソールで `aws-study-decoupling-main-queue` の残数が `0`、`aws-study-decoupling-dlq` に `orderId: 1002` が退避されていること。

### 4. 障害復旧（バグ修正 → DLQ Redrive）

`ForceError=false` に戻してスタックを更新します。

```bash
aws cloudformation deploy \
  --template-file saa-labs/01-serverless-decoupling/serverless-decoupling.yml \
  --stack-name aws-study-decoupling \
  --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides ForceError=false
```

1. SQSコンソールで `aws-study-decoupling-dlq` を開く。
2. **[DLQ再処理を開始]** → 送信先にソースキュー（`aws-study-decoupling-main-queue`）を指定して実行。
3. CloudWatch Logsで `orderId: 1002` がエラーなく正常終了し、Main Queue / DLQともに残数 `0` になることを確認。

### 5. クリーンアップ（課金ゼロ確認）

```bash
aws cloudformation delete-stack --stack-name aws-study-decoupling
```