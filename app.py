"""Emma - AI course assistant backend (one file, two Lambda handlers).
api_handler    : HTTP API behind Cognito login (chat, chats, PDFs, question log, monitor)
ingest_handler : runs when a PDF lands in S3 -> reads pages -> chunks -> DynamoDB (+ embeddings in Bedrock mode)

AI_PROVIDER switch:
  "gemini"  (default) Google Gemini API writes the answers; Lambda finds the right pages with keyword search.
            The API key lives in AWS Secrets Manager, never in code.
  "bedrock" Amazon Bedrock: Titan embeddings for search + Nova Lite for answers. This was the first design;
            it is kept because the project account's Bedrock quotas are 0 (see README), so it can be
            switched back on with one setting once AWS lifts them.
"""
import array, io, json, math, operator, os, re, time, urllib.error, urllib.parse, urllib.request, uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import boto3
from boto3.dynamodb.conditions import Key
from botocore.config import Config
from botocore.exceptions import ClientError

E = os.environ
br = boto3.client("bedrock-runtime", region_name=E.get("BEDROCK_REGION") or None, config=Config(retries={"max_attempts": 5, "mode": "adaptive"}))
s3 = boto3.client("s3", config=Config(signature_version="s3v4"))
cw = boto3.client("cloudwatch")
sm = boto3.client("secretsmanager")
ddb = boto3.resource("dynamodb")
LIB, CHATS, QLOG = (ddb.Table(E.get(k, k.lower())) for k in ("LIBRARY", "CHATS", "QLOG"))
BUCKET = E.get("DOCS_BUCKET", "")
CHAT_MODEL = E.get("CHAT_MODEL", "amazon.nova-lite-v1:0")
EMBED_MODEL = E.get("EMBED_MODEL", "amazon.titan-embed-text-v2:0")
PROVIDER = E.get("AI_PROVIDER", "gemini").lower()
GEMINI_MODEL = E.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"
MAX_MB, WINDOW = 20, 8  # max PDF size, pages explained per reply

BASE = ("You are Emma, a warm, clear AI course assistant who helps students study. Explain simply, use short "
        "paragraphs and lists, and cite sources like (Lecture2.pdf, p.5) after facts taken from the material. ")
COURSE = BASE + ("Answer ONLY from the course material provided. Never use outside knowledge for course questions. "
                 "If the material does not contain the answer, say you could not find it in the uploaded PDFs and "
                 "suggest rephrasing or uploading the right PDF. If the user only greets you or asks what you can do, "
                 "reply briefly and kindly and invite a question about their PDFs. For quizzes, flashcards or study "
                 "guides, build them only from the material and put quiz answers at the end.")
FREE = BASE + ("You may chat normally and answer general questions. If the material helps, use it and cite it.")
PAGES = re.compile(r"\bpages?\s*(\d{1,4})(?:\s*(?:-|–|to|through|and)\s*(\d{1,4}))?", re.I)
WHOLE = re.compile(r"\b(whole|entire|full|overview|study guide|flashcards?|quiz)\b|"
                   r"\bsummari[sz]e\s+(this|the|my)\s+(pdf|document|file|lecture|slides)", re.I)
_cache, _secret = {}, {}
STOP = set("""a an the and or but if of to in on at for from by with about as is are was were be been being it its
this that these those what which who whom how why when where do does did can could would should will shall may might
i you he she we they me my your our their him her them please explain tell give show describe define""".split())


class AIBusy(Exception):
    pass


def words(text):
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1 and w not in STOP]


def gemini_key():
    if "key" not in _secret:
        raw = sm.get_secret_value(SecretId=E["GEMINI_SECRET"])["SecretString"]
        _secret["key"] = raw.strip().strip("{}\"' ").strip()  # forgive a key pasted inside {} or quotes
    return _secret["key"]


def ask_ai(system, messages, max_tokens):
    """Send the conversation to the chosen AI service and return the answer text."""
    if PROVIDER == "bedrock":
        try:
            out = br.converse(modelId=CHAT_MODEL, system=[{"text": system}], messages=messages,
                              inferenceConfig={"maxTokens": max_tokens, "temperature": 0.3})
            return out["output"]["message"]["content"][0]["text"]
        except ClientError as ex:
            print("Bedrock error", ex)
            raise AIBusy() from ex
    body = {"systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "model" if m["role"] == "assistant" else "user",
                          "parts": [{"text": m["content"][0]["text"]}]} for m in messages],
            "generationConfig": {"maxOutputTokens": max_tokens * 2, "temperature": 0.3}}
    req = urllib.request.Request(GEMINI_URL.format(GEMINI_MODEL), data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "x-goog-api-key": gemini_key()})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            data = json.loads(r.read())
        parts = data["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip() or "(no answer)"
    except (urllib.error.URLError, KeyError, IndexError, ClientError) as ex:
        detail = ex.read().decode()[:300] if isinstance(ex, urllib.error.HTTPError) else repr(ex)
        print("Gemini error", detail)
        raise AIBusy() from ex


def resp(code, body):
    return {"statusCode": code, "headers": {"Content-Type": "application/json"}, "body": json.dumps(body, default=int)}


def clean_name(n):
    n = re.sub(r"(?i)\.pdf$", "", os.path.basename(str(n)).strip())
    return (re.sub(r"[^A-Za-z0-9 ._()-]", "_", n)[:80].strip(" .") or "document") + ".pdf"


def embed(text):
    r = br.invoke_model(modelId=EMBED_MODEL, body=json.dumps(
        {"inputText": text[:8000], "dimensions": 256, "normalize": True}))
    return array.array("f", json.loads(r["body"].read())["embedding"])


def query_all(table, cond, **kw):
    items = []
    while True:
        r = table.query(KeyConditionExpression=cond, **kw)
        items += r["Items"]
        if "LastEvaluatedKey" not in r:
            return items
        kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def chunks_for(user, doc=None):
    hit = _cache.get((user, doc))
    if hit and time.time() - hit[0] < 30:
        return hit[1]
    prefix = f"CH#{doc}#" if doc else "CH#"
    rows = query_all(LIB, Key("user").eq(user) & Key("sk").begins_with(prefix),
                     ProjectionExpression="sk, #t, emb", ExpressionAttributeNames={"#t": "text"})
    items = []
    for i in rows:
        v = None
        if "emb" in i:
            v = array.array("f")
            v.frombytes(bytes(getattr(i["emb"], "value", i["emb"])))
        items.append((i["sk"], i["text"], v))
    _cache[(user, doc)] = (time.time(), items)
    return items


def search(user, question, doc=None, k=6):
    items = chunks_for(user, doc)
    if not items:
        return []
    if PROVIDER == "bedrock" and all(v is not None for _, _, v in items):  # meaning search with embeddings
        q = embed(question)
        best = sorted(((sum(map(operator.mul, q, v)), sk, t) for sk, t, v in items), reverse=True)[:k]
        best = [b for b in best if b[0] >= 0.2]
    else:  # keyword search (BM25): pieces sharing rare question words score highest
        qw = set(words(question))
        docs = [(sk, t, Counter(words(t))) for sk, t, _ in items]
        n, avg = len(docs), (sum(sum(c.values()) for _, _, c in docs) / len(docs)) or 1
        df = Counter(w for _, _, c in docs for w in qw if w in c)
        scored = []
        for sk, t, c in docs:
            size, s = sum(c.values()), 0.0
            for w in qw:
                if c[w]:
                    idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
                    s += idf * c[w] * 2.2 / (c[w] + 1.2 * (0.25 + 0.75 * size / avg))
            if s > 0:
                scored.append((s, sk, t))
        best = sorted(scored, reverse=True)[:k]
    return [{"doc": sk.split("#")[1], "page": int(sk.split("#")[2]), "text": t} for s, sk, t in best]


def get_pages(user, doc, start, end):
    rows = query_all(LIB, Key("user").eq(user) & Key("sk").between(f"PG#{doc}#{start:04d}", f"PG#{doc}#{end:04d}"))
    return [(int(i["sk"].rsplit("#", 1)[1]), i["text"]) for i in rows]


def list_docs(user):
    rows = query_all(LIB, Key("user").eq(user) & Key("sk").begins_with("DOC#"))
    return [{"name": i["sk"][4:], "status": i["status"], "pages": int(i.get("pages", 0)),
             "chunks": int(i.get("chunks", 0)), "error": i.get("error", ""), "updated": int(i["updated"])} for i in rows]


def wipe(user, name):
    for prefix in (f"PG#{name}#", f"CH#{name}#"):
        rows = query_all(LIB, Key("user").eq(user) & Key("sk").begins_with(prefix), ProjectionExpression="sk")
        with LIB.batch_writer() as bw:
            for r in rows:
                bw.delete_item(Key={"user": user, "sk": r["sk"]})
    _cache.clear()


def finish(user, email, sid, msg, mode, doc, answer, sources, t0, **extra):
    now = int(time.time() * 1000)
    extra = {k: v for k, v in extra.items() if v}
    CHATS.put_item(Item={"user": user, "sk": f"MSG#{sid}#{now:013d}a", "role": "user", "text": msg, "mode": mode})
    CHATS.put_item(Item={"user": user, "sk": f"MSG#{sid}#{now + 1:013d}b", "role": "assistant", "text": answer,
                         "sources": sources, "mode": mode, **extra})
    CHATS.update_item(Key={"user": user, "sk": f"SESS#{sid}"},
                      UpdateExpression="SET #t = if_not_exists(#t, :t), #u = :u",
                      ExpressionAttributeNames={"#t": "title", "#u": "updated"},
                      ExpressionAttributeValues={":t": msg[:60], ":u": now})
    QLOG.put_item(Item={"user": user, "ts": f"{now:013d}", "email": email, "session": sid, "mode": mode,
                        "doc": doc or "all", "question": msg, "answer": answer[:500], "sources": sources,
                        "ms": int((time.time() - t0) * 1000)})
    return resp(200, {"answer": answer, "sources": sources, "session_id": sid, **extra})


def chat(user, email, b):
    t0 = time.time()
    msg = (b.get("message") or "").strip()[:2000]
    if not msg:
        return resp(400, {"error": "Please type a message."})
    mode = "free" if b.get("mode") == "free" else "course"
    doc, task, sid = b.get("doc") or None, (b.get("task") or msg)[:2000], b.get("session_id") or uuid.uuid4().hex[:12]
    pm, window = PAGES.search(task), b.get("pages")
    docmode, sources, nxt, outside = bool(window or pm or WHOLE.search(task)), [], None, False
    args = (user, email, sid, msg, mode)

    if docmode:  # explain pages / whole PDF, one window at a time
        docs = {d["name"]: d for d in list_docs(user) if d["status"] == "ready"}
        doc = doc if doc in docs else (next(iter(docs)) if len(docs) == 1 else None)
        if not doc:
            a = ("Which PDF do you mean? Pick one from the PDF menu under the message box, then ask again."
                 if docs else "I don't have any ready PDFs yet. Upload one in the My PDFs tab and I'll help right away.")
            return finish(*args, None, a, [], t0)
        total = docs[doc]["pages"]
        req_end = int(pm.group(2) or pm.group(1)) if pm else total
        s, e = (int(window[0]), int(window[1])) if window else ((int(pm.group(1)), req_end) if pm else (1, WINDOW))
        if s > total:
            return finish(*args, doc, f"{doc} has only {total} pages, so there is no page {s}. Try a page from 1 to {total}.", [], t0)
        s = max(1, s)
        e = max(s, min(e, total, s + WINDOW - 1))
        pages = get_pages(user, doc, s, e)
        if not pages:
            return finish(*args, doc, f"I couldn't find readable text on those pages of {doc} (it has {total} pages).", [], t0)
        if e < min(req_end, total):
            nxt = [e + 1, min(e + WINDOW, total)]
        sources = [{"file": doc, "page": p} for p, _ in pages]
        ctx = "\n\n".join(f"--- Page {p} ---\n{t}" for p, t in pages)
        content = (f"<material file='{doc}' pages='{s}-{e}' of='{total}'>\n{ctx}\n</material>\n\nRequest: {task}\n"
                   f"(Cover only these pages; they are part of a longer document.)")
        system, tokens = COURSE, 1800
    else:  # normal question: search all (or one) PDF
        hits = search(user, msg, doc)
        seen = []
        for h in hits:
            if {"file": h["doc"], "page": h["page"]} not in seen:
                seen.append({"file": h["doc"], "page": h["page"]})
        sources, outside = seen, (mode == "free" and not hits)
        ctx = "\n\n".join(f"[{h['doc']}, p.{h['page']}] {h['text']}" for h in hits) or "(nothing relevant found in the uploaded PDFs)"
        content, system, tokens = f"<context>\n{ctx}\n</context>\n\n{msg}", (COURSE if mode == "course" else FREE), 900

    rows = CHATS.query(KeyConditionExpression=Key("user").eq(user) & Key("sk").begins_with(f"MSG#{sid}#"),
                       ScanIndexForward=False, Limit=6)["Items"][::-1]
    while rows and rows[0]["role"] != "user":
        rows.pop(0)
    messages = [{"role": r["role"], "content": [{"text": r["text"]}]} for r in rows]
    messages.append({"role": "user", "content": [{"text": content}]})
    try:
        answer = ask_ai(system, messages, tokens)
    except AIBusy:
        return resp(502, {"error": "Emma is busy right now. Please try again in a moment."})
    return finish(*args, doc, answer, sources, t0, outside=outside, next=nxt)


def upload_url(user, b):
    name = clean_name(b.get("name", ""))
    post = s3.generate_presigned_post(
        BUCKET, f"{user}/{name}", Fields={"Content-Type": "application/pdf"},
        Conditions=[{"Content-Type": "application/pdf"}, ["content-length-range", 1, MAX_MB * 1024 * 1024]],
        ExpiresIn=300)
    LIB.put_item(Item={"user": user, "sk": f"DOC#{name}", "status": "uploading", "pages": 0, "chunks": 0,
                       "updated": int(time.time() * 1000)})
    return resp(200, {"post": post, "name": name})


def delete_doc(user, name):
    name = clean_name(name)
    s3.delete_object(Bucket=BUCKET, Key=f"{user}/{name}")
    wipe(user, name)
    LIB.delete_item(Key={"user": user, "sk": f"DOC#{name}"})
    return resp(200, {"deleted": name})


def metrics():
    end = datetime.now(timezone.utc)

    def q(i, ns, metric, dim, stat="Sum"):
        return {"Id": i, "MetricStat": {"Metric": {"Namespace": ns, "MetricName": metric, "Dimensions": [dim]},
                                        "Period": 300, "Stat": stat}}
    fn, api = {"Name": "FunctionName", "Value": E["API_FUNCTION"]}, {"Name": "ApiId", "Value": E["API_ID"]}
    r = cw.get_metric_data(StartTime=end - timedelta(hours=1), EndTime=end, MetricDataQueries=[
        q("req", "AWS/ApiGateway", "Count", api), q("err", "AWS/ApiGateway", "5xx", api),
        q("lat", "AWS/ApiGateway", "Latency", api, "Average"), q("conc", "AWS/Lambda", "ConcurrentExecutions", fn, "Maximum")])
    series = {x["Id"]: [[t.isoformat(), v] for t, v in sorted(zip(x["Timestamps"], x["Values"]))] for x in r["MetricDataResults"]}
    alarms = cw.describe_alarms(AlarmNames=E["ALARMS"].split(","))["MetricAlarms"]
    return resp(200, {"series": series, "alarms": [{"name": a["AlarmName"], "state": a["StateValue"]} for a in alarms]})


def api_handler(event, _ctx):
    c = event["requestContext"]["authorizer"]["jwt"]["claims"]
    user, email = c["sub"], c.get("email", "")
    route, sid = event["routeKey"], (event.get("pathParameters") or {}).get("id")
    qs = event.get("queryStringParameters") or {}
    try:
        body = json.loads(event["body"]) if event.get("body") else {}
        if route == "POST /chat":
            return chat(user, email, body)
        if route == "GET /sessions":
            rows = query_all(CHATS, Key("user").eq(user) & Key("sk").begins_with("SESS#"))
            rows.sort(key=lambda i: -int(i["updated"]))
            return resp(200, [{"id": i["sk"][5:], "title": i["title"], "updated": i["updated"]} for i in rows])
        if route == "GET /sessions/{id}":
            rows = query_all(CHATS, Key("user").eq(user) & Key("sk").begins_with(f"MSG#{sid}#"))
            return resp(200, [{k: i.get(k) for k in ("role", "text", "sources", "outside", "next", "mode")} for i in rows])
        if route == "DELETE /sessions/{id}":
            rows = query_all(CHATS, Key("user").eq(user) & Key("sk").begins_with(f"MSG#{sid}#"), ProjectionExpression="sk")
            with CHATS.batch_writer() as bw:
                for i in rows:
                    bw.delete_item(Key={"user": user, "sk": i["sk"]})
                bw.delete_item(Key={"user": user, "sk": f"SESS#{sid}"})
            return resp(200, {"deleted": sid})
        if route == "GET /docs":
            return resp(200, list_docs(user))
        if route == "POST /docs/upload-url":
            return upload_url(user, body)
        if route == "DELETE /docs":
            return delete_doc(user, qs.get("name", ""))
        if route == "GET /log":
            rows = QLOG.query(KeyConditionExpression=Key("user").eq(user), ScanIndexForward=False, Limit=100)["Items"]
            return resp(200, [{k: i.get(k) for k in ("ts", "mode", "doc", "question", "answer", "sources", "ms")} for i in rows])
        if route == "GET /metrics":
            return metrics()
    except Exception as ex:  # details go to CloudWatch Logs, not to the user
        print("ERROR", repr(ex))
        return resp(500, {"error": "Something went wrong. Please try again."})
    return resp(404, {"error": "Not found"})


def ingest_handler(event, _ctx):
    from pypdf import PdfReader
    for rec in event["Records"]:
        bucket, key = rec["s3"]["bucket"]["name"], urllib.parse.unquote_plus(rec["s3"]["object"]["key"])
        user, _, name = key.partition("/")
        meta = {"user": user, "sk": f"DOC#{name}", "status": "indexing", "pages": 0, "chunks": 0, "updated": int(time.time() * 1000)}
        LIB.put_item(Item=meta)
        try:
            reader = PdfReader(io.BytesIO(s3.get_object(Bucket=bucket, Key=key)["Body"].read()))
            pages = [(i, " ".join((p.extract_text() or "").split())) for i, p in enumerate(reader.pages, 1)]
            pieces = [(i, n, t[j:j + 900]) for i, t in pages for n, j in enumerate(range(0, len(t), 750)) if len(t[j:j + 900]) >= 40]
            if not pieces:
                raise ValueError("No readable text found (is this a scanned PDF?)")
            vecs = [None] * len(pieces)
            if PROVIDER == "bedrock":  # embeddings are only needed for Bedrock's meaning search
                with ThreadPoolExecutor(6) as ex:
                    vecs = list(ex.map(lambda p: embed(p[2]), pieces))
            wipe(user, name)
            with LIB.batch_writer() as bw:
                for i, t in pages:
                    if t:
                        bw.put_item(Item={"user": user, "sk": f"PG#{name}#{i:04d}", "text": t[:8000]})
                for (i, n, c), v in zip(pieces, vecs):
                    item = {"user": user, "sk": f"CH#{name}#{i:04d}#{n:03d}", "text": c}
                    if v is not None:
                        item["emb"] = v.tobytes()
                    bw.put_item(Item=item)
            meta.update(status="ready", pages=len(pages), chunks=len(pieces))
        except Exception as ex:
            print("INGEST ERROR", repr(ex))
            meta.update(status="failed", error=str(ex)[:200])
        meta["updated"] = int(time.time() * 1000)
        LIB.put_item(Item=meta)
