# Emma · AI course assistant

Emma answers questions from your course PDFs. Students sign in, upload PDFs, and chat: Emma explains a page or a whole
PDF (a few pages at a time), makes quizzes, flashcards and study guides, and always shows the PDF and page she used.
Everything runs on AWS and is created by Terraform.

**Try the screens first, no AWS needed:** open `frontend/index.html` in a browser (or run `python -m http.server 8000`
inside `frontend/`). It starts in preview mode with fake data; any email and password work.

## Files
| File | What it is |
|---|---|
| `frontend/index.html` | The whole website: landing and sign-in page, chat, My PDFs, question log, monitor |
| `backend/app.py` | The whole backend: API Lambda and the PDF-indexing Lambda |
| `infra/main.tf` | All AWS resources, dashboard, alarms and budget alert |
| `tests/loadtest.py` | Load test (Python only) that makes the CSV and graph |
| `.github/workflows/deploy.yml` | CI/CD: validate, then deploy on every push to `main` |

## How it works
```
Browser ─HTTPS─> CloudFront ─> S3 (website)
   │ sign in (Cognito) -> token
   └─> API Gateway (checks token) -> Lambda "api" ─> finds the right PDF pages (keyword search in DynamoDB)
                                            ├──────> Google Gemini API writes the answer (key in AWS Secrets Manager)
                                            └──────> DynamoDB: library (PDF pages + pieces), chats, question log
Upload: browser -> S3 (private, encrypted) -> Lambda "ingest" reads pages, splits them into pieces -> DynamoDB
Watching: CloudWatch dashboard + 2 alarms -> SNS email · Budget alert · Terraform + GitHub Actions deploy everything
```
Service model: FaaS (Lambda) + PaaS (API Gateway, DynamoDB, Cognito, S3, CloudFront, Secrets Manager) + SaaS (Gemini API).
Deployment model: public cloud (AWS, with Google's Gemini API as the managed AI service).

## The AI part: Gemini now, Bedrock kept
Emma follows the RAG pattern: first Lambda **retrieves** the PDF pieces that match the question, then the AI
**generates** an answer from those pieces only and cites the pages.

- **Now (`ai_provider = "gemini"`):** Lambda finds the pieces with keyword search (BM25) and Google's Gemini API
  (`gemini-3.5-flash-lite`, free tier) writes the answer.
- **First design (`ai_provider = "bedrock"`):** Amazon Bedrock, with Titan Text Embeddings V2 for meaning search and Nova
  Lite for answers. The code is still here. On the project account every Bedrock quota is 0 (Nova Lite: 0 tokens per day,
  0 requests per minute; calls fail with "Too many tokens per day"), which AWS applies to some new accounts. We opened an
  AWS support case. When the quotas are raised: `terraform apply -var "ai_provider=bedrock" ...` and re-upload the PDFs.

## The 7 requirements, and where they live
| Requirement | Where |
|---|---|
| 1 Live public URL | CloudFront URL (`site_url` output) |
| 2 At least 3 services | S3, CloudFront, Lambda, API Gateway, DynamoDB, Cognito, Secrets Manager, CloudWatch, SNS + Gemini API (AI) |
| 3 Security | Cognito login + JWT check at API Gateway; HTTPS; S3 and DynamoDB encrypted at rest; TLS-only bucket policies; one least-privilege IAM role per Lambda; every user sees only their own PDFs and chats; no keys in code |
| 4 Scalability | Serverless (Lambda, API Gateway, DynamoDB on-demand) + `tests/loadtest.py` |
| 5 Monitoring | CloudWatch dashboard `emma`, alarms `emma-api-errors` and `emma-api-5xx` (email), in-site Monitor tab |
| 6 Automation | Terraform (`infra/`) + GitHub Actions |
| 7 Report | Not part of this repo |

Features: Course only / Chat freely switch, PDF picker, "Explain page 5", "Explain pages 3 to 6", whole-PDF overview,
quiz, flashcards, study guide, chat history, question log with search and CSV export.

## Hand-over checklist: the little things left to do
Do these in order, on the AWS account that will host Emma (Windows PowerShell commands shown).

1. **AWS login on the laptop.** Install the AWS CLI, Terraform and Python 3.11+, log in with `aws login --profile team` (region `eu-north-1`),
   then `aws sts get-caller-identity` must print an account. Use an IAM user, not the root account.
2. **Get a Gemini API key.** Open https://aistudio.google.com, sign in with Google, choose **Get API key** and create one.
   Keep it private: never put it in code, Git or chat.
3. **Check quotas (new accounts).** In Service Quotas, look at Lambda "Concurrent executions" (some new accounts only get 10).
   Low values can throttle the load test; request an increase if so.
4. **Create a bucket for Terraform's state** (any unique name):
   `aws s3 mb s3://YOUR-STATE-BUCKET --region eu-north-1`
5. **Install the PDF library into the backend folder** (run in the project root):
   `pip install pypdf --target backend`
6. **Deploy:**
   ```
   cd infra
   terraform init -backend-config="bucket=YOUR-STATE-BUCKET" -backend-config="key=emma.tfstate" -backend-config="region=eu-north-1"
   terraform apply -var "alert_email=YOU@EXAMPLE.COM"
   ```
7. **Store the Gemini key in AWS** (once): AWS console -> **Secrets Manager** -> secret `emma/gemini-api-key` ->
   **Retrieve secret value** -> **Set secret value** -> choose **Plaintext**, paste only the key, **Save**.
   (Or in CloudShell: `aws secretsmanager put-secret-value --secret-id emma/gemini-api-key --secret-string "YOUR_KEY"`.)
   Until this is done, Emma replies "Emma is busy right now".
8. **Confirm the emails.** AWS sends a subscription email for the alarms and one for the budget. Click Confirm in the alarm one,
   otherwise no alarm email will arrive.
9. **Open `site_url`** (printed at the end, or `terraform output site_url`), create an account, enter the emailed code, then upload a PDF in **My PDFs**. Wait for "Ready".
10. **Load test** with a test account:
   ```
   python tests/loadtest.py --api <api_url> --client-id <client_id> --email you@example.com --password "YourPass1" --users 15 --seconds 90
   python tests/loadtest.py ... --light      # same, without calling the AI
   ```
   Screenshot the output, `loadtest_graph.png`, and the CloudWatch dashboard (concurrency and requests rising).
11. **Alarm demo.** `aws cloudwatch set-alarm-state --alarm-name emma-api-errors --state-value ALARM --state-reason demo` then show the email and the Monitor tab.
12. **Pipeline.** Push the repo to GitHub, add secrets `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `TF_STATE_BUCKET`, `ALERT_EMAIL`,
    then push a small change to `main` and show the green run.
13. **After grading, delete everything:** `cd infra; terraform destroy -var "alert_email=YOU@EXAMPLE.COM"`, then remove the state bucket.

Outside the code (not included): the written report with the cost estimate from the AWS Pricing Calculator, and the team registration.

## Notes and limits
- Each user has a private library: nobody sees another user's PDFs, chats or log.
- Only text PDFs work (scanned images have no text). Max 20 MB per PDF. "Page 5" is the 5th page of the file.
- Emma explains up to 8 pages per reply and offers a Continue button for the rest.
- Cost: almost everything is in the free tier. Gemini's free tier covers the demo (about 500 requests a day for Flash-Lite).
  Secrets Manager costs about $0.40 per month for the one secret.
- If you upload PDFs while in Bedrock mode and later switch modes (or the other way round), upload them again.
- The budget alert is set to $10 per month (`budget_usd` variable).
- Re-uploading a PDF with the same name replaces the old one.
