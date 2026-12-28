# AWS Infrastructure Portfolio (CloudFormation / IaC)

[![CloudFormation CI](https://github.com/Harmoniccolors/aws-3tier-cfn/actions/workflows/cfn-ci.yml/badge.svg)](https://github.com/Harmoniccolors/aws-3tier-cfn/actions/workflows/cfn-ci.yml)

> 📘 **設計意図・実環境検証ログ（Zenn）**  
> [CloudFormationで3層Web構成を4スタック分割した設計判断とAI出力の比較監査](https://zenn.dev/harmoniccolors/articles/c44502fe266e4e)

## 1. プロジェクト概要・目的
AWS上の3層Webアプリケーション基盤（VPC / ALB / EC2 / RDS / S3 / CloudWatch監視）を、CloudFormation（YAML）を用いてコード化（Infrastructure as Code）したポートフォリオです。

単にリソースを構築するだけでなく、実務の運用・保守を見据えた以下の3点を設計の軸としています。
1. **標準化と再現性:** 手作業による設定ミスや属人化を排し、誰が実行しても同一環境を安全に構築・削除できること。
2. **認知負荷と探索コストの削減:** 1ファイル200行以内・1責務の単位にスタックを分割し、コードレビュー性と保守性を高めること。
3. **設計根拠の言語化:** 手動構築（VS Code）とAIツール（Google Antigravity）による出力の比較検証を通じて、セキュリティ・コスト・可用性のトレードオフを明文化すること。

---

## 2. システム構成・採用技術
- **Network:** VPC (`10.0.0.0/16`), Public Subnet × 2 / Private Subnet × 2（`!GetAZs` による動的AZ割り当て）, Internet Gateway, Public / Private 分離 Route Table
- **Security:** 3層分離された Security Group（ELB → EC2:8080 → RDS:3306 の最小権限参照制御 / SSH 22番ポート完全廃止）, EC2用 SSM最小権限 IAM Role (`AmazonSSMManagedInstanceCore`)
- **Compute & Storage:** EC2 (Amazon Linux 2023 / `t3.micro` / SSMパラメータによる最新AMI自動解決 / SSM Session Manager接続), Application Load Balancer (ALB), Target Group, S3 (ALBアクセスログ保管・30日ライフサイクル削除・パブリックアクセス完全ブロック)
- **Database & Monitoring:** RDS for MySQL 8.0 (`db.t4g.micro` / Private Subnet配置 / ストレージ暗号化有効 / `PubliclyAccessible: false` / `DeletionPolicy: Snapshot` & `UpdateReplacePolicy: Snapshot`), CloudWatch Logs (14日保持), CloudWatch Alarms (EC2高CPU・ALB異常ホスト検知), SNS (メール通知)
- **CI/CD:** GitHub Actions, AWS OIDC認証（長期アクセスキー廃止）, `cfn-lint`, `aws cloudformation validate-template`
- **Tools & Workflow:** AWS CLI v2, CloudFormation (YAML), Git / GitHub, VS Code, Google Antigravity

---

## 3. ディレクトリ構成
```text
aws-3tier-cfn/
├── .github/
│   └── workflows/
│       └── cfn-ci.yml             # GitHub Actions (cfn-lint & OIDC validate-template)
├── README.md                      # プロジェクト概要・設計意図・デプロイ手順
├── 01-network.yml                 # ネットワーク基盤 (VPC, 動的AZ Subnets, IGW, Public/Private RouteTable)
├── 02-security.yml                # セキュリティ基盤 (ELB / EC2 / RDS 用 Security Groups)
├── 03-compute.yml                 # コンピュート・負荷分散層 (EC2, SSM IAM Role, ALB, S3 Logs)
└── 04-database-monitoring.yml     # DB・監視層 (RDS, CloudWatch Logs, SNS, Alarms)
```

---

## 4. 設計意図とトレードオフ（手動構築 × AI比較検証）

手動構築（VS Code）とAIツール（Google Antigravity）の出力を比較検証し、セキュリティ・コスト・運用性の観点から以下を設計判断として採用しています。

| 観点 | 採用した設計 | 設計意図・トレードオフの判断 |
| :--- | :--- | :--- |
| **セキュリティ（最小権限）** | SSH（22番）完全廃止＋SSM Session Manager導入<br>SGの3層参照（ELB→EC2→RDS）<br>Private用RouteTable分離・RDS暗号化有効 | 踏み台サーバやキーペア管理・IP制限の運用負荷を排除。RDSは `StorageEncrypted: true` と `PubliclyAccessible: false` を明示し、静的解析や監査基準に準拠。 |
| **コスト最適化** | `t3.micro` / `db.t4g.micro` (`gp3`) 採用<br>S3ログ30日削除・CloudWatch Logs 14日保持<br>NAT Gateway・Secrets Managerは未導入 | ログの無期限蓄積による課金を防止。検証環境での固定費を抑えるため、DB認証は `NoEcho: true` のパラメータ渡しとし、本番化時にSecrets Manager（`ManageMasterUserPassword`）へ切り替える方針。 |
| **保守性・再現性** | ライフサイクル別の4スタック分割（各170行以内）<br>動的AZ取得（`!GetAZs`）・SSMパラメータで最新AMI自動解決 | ネットワーク層（変更頻度低）とアプリ・監視層（変更頻度高）を分離し、変更時の影響範囲とレビュー負荷を最小化。AZ名やAMI IDのハードコードを排除し、他リージョン展開や陳腐化を防止。 |
| **可用性・運用配慮** | ALB/SubnetのマルチAZ構成<br>RDSの `DeletionPolicy` & `UpdateReplacePolicy: Snapshot` | スタック削除時だけでなく置換を伴う更新時のデータ保護も担保。EC2高CPU・ALB異常ホスト検知をCloudWatch Alarm＋SNSで自動通知する最小限の監視基盤を実装。 |

---

## 5. CI/CD（自動検証パイプライン）

Pull Request および `main` ブランチへのプッシュ時（`.yml` 変更時）に、GitHub Actions（`.github/workflows/cfn-ci.yml`）で以下2つのチェックを自動実行しています。

1. **Static Lint（`cfn-lint`）**
   - テンプレートの構文・ベストプラクティス違反を静的検査。
   - コスト0円で改善できる警告（動的AZ取得・`UpdateReplacePolicy: Snapshot`）はすべて修正し、検証環境のコスト判断で採用した `NoEcho` パラメータ（`W1011`）のみRDSリソースの `Metadata` で理由付き抑制。
2. **AWS Validate Template（OIDC認証）**
   - IAMユーザーの長期アクセスキーを一切使わず、**GitHub OIDC（一時認証情報）** でAWSへ認証。
   - IAMロールの権限は `cloudformation:ValidateTemplate` のみに限定（最小権限）し、ジョブ単位での `id-token: write` 分離とログ上のアカウントIDマスク（`mask-aws-account-id: true`）を実施。

---

## 6. デプロイ・削除手順（AWS CLI）

### 前提条件
- AWS CLI v2 がインストール・設定済みであること（対象リージョン：`ap-northeast-1`）

### 1. 構文チェック（任意・推奨）
```bash
for f in 01-network.yml 02-security.yml 03-compute.yml 04-database-monitoring.yml; do
  aws cloudformation validate-template --template-body file://$f > /dev/null && echo "OK: $f"
done
```

### 2. スタック構築（依存関係順に実行）
※`03-compute.yml` はSSM用IAMロールを作成するため `--capabilities CAPABILITY_IAM` が必要です。

```bash
# 1. ネットワーク基盤
aws cloudformation deploy \
  --template-file 01-network.yml \
  --stack-name aws-study-network

# 2. セキュリティグループ基盤
aws cloudformation deploy \
  --template-file 02-security.yml \
  --stack-name aws-study-security

# 3. コンピュート・ALB・ログ用S3
aws cloudformation deploy \
  --template-file 03-compute.yml \
  --stack-name aws-study-compute \
  --capabilities CAPABILITY_IAM

# 4. RDS・CloudWatch監視・SNS通知
aws cloudformation deploy \
  --template-file 04-database-monitoring.yml \
  --stack-name aws-study-db-monitoring \
  --parameter-overrides \
    DBMasterUserPassword='<YOUR_STRONG_PASSWORD>' \
    AlertEmailAddress='<YOUR_EMAIL_ADDRESS>'
```
デプロイ後、指定したメールアドレス宛にSNSの確認メールが届くため、`Confirm subscription` をクリックしてアラート通知を有効化します。

### 3. 環境削除（作成と逆順に実行）
不要な課金を防ぐため、検証完了後は依存関係の逆順で削除します。

```bash
# 1. DB・監視層を削除（DeletionPolicy: Snapshot により最終スナップショットが作成されます）
aws cloudformation delete-stack --stack-name aws-study-db-monitoring
aws cloudformation wait stack-delete-complete --stack-name aws-study-db-monitoring

# 2. ALBアクセスログ用S3バケットを空にしてからコンピュート層を削除
ACCOUNT_ID=$(aws sts get-caller-identity --query Account --output text)
aws s3 rm "s3://aws-study-alb-logs-${ACCOUNT_ID}-ap-northeast-1" --recursive

aws cloudformation delete-stack --stack-name aws-study-compute
aws cloudformation wait stack-delete-complete --stack-name aws-study-compute

# 3. セキュリティ層・ネットワーク層を削除
aws cloudformation delete-stack --stack-name aws-study-security
aws cloudformation wait stack-delete-complete --stack-name aws-study-security

aws cloudformation delete-stack --stack-name aws-study-network
aws cloudformation wait stack-delete-complete --stack-name aws-study-network
```
※課金を完全に止めるため、スタック削除後にRDSコンソールに残った手動スナップショットも必要に応じて削除してください。

---

## 7. 今後の拡張予定（Roadmap）
- [x] **CI/CDの自動化:** GitHub Actions ＋ OIDC認証（長期アクセスキー廃止）による `cfn-lint` / `validate-template` の自動検証パイプライン導入
- [ ] **アカウント監査基盤の分離構築:** CloudTrail / AWS Config 等を3層アプリとはライフサイクルを分けた別スタックでコード化
- [ ] **通信・認証のさらなる強化:** ACM＋Route 53を用いたALBのHTTPS（443）化、および別リソース切り出し（循環参照回避）によるSecurity Group Egressの厳格化
- [ ] **シークレット管理の本番対応:** RDSの `ManageMasterUserPassword` によるSecrets Manager統合と自動ローテーション
- [ ] **可視化・マルチIaC比較:** システム構成図（Architecture Diagram）の追加、およびTerraformによる同等構成の実装比較

## トラブルシューティング補助CLI (`tools/cfn_log.py`)

CloudFormation のエラーから連鎖ノイズを除外し、真因の抽出（簡易日本語ヒント付き）と「失敗 → 解決」の所要時間・メモをローカルへ記録する検証用CLIです。

* **必要なIAM権限（Read-Only・最小権限）:** `cloudformation:DescribeStacks` / `cloudformation:DescribeStackEvents`
* **ローカル出力・除外対象:** `logs/`・`tmp/`・`.venv/` は `.gitignore` 済み（12桁AWSアカウントIDは自動マスク）

### セットアップ・実行例

```bash
python3 -m venv .venv
.venv/bin/pip install boto3

# 失敗時（真因抽出・記録）と解決時（所要時間・メモ記録）で同じコマンドを使用
.venv/bin/python tools/cfn_log.py -s <対象スタック名>
.venv/bin/python tools/cfn_log.py -s <対象スタック名> -m "修正内容の1行メモ"
```

### 関連解説記事（Zenn）

* 設計・コード・実ログ検証: [CloudFormationの失敗→解決を追う最小CLIを作った](https://zenn.dev/harmoniccolors/articles/5fe5ca103ad6f0)
* ツール導入不要の逆引き集: [VS Code・SSH・CFn 逆引きエラー英単語集](https://zenn.dev/harmoniccolors/articles/ec1a6a596050db)