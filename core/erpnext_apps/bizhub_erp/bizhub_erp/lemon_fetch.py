"""隔离运行柠檬云官方命令行。只放行官方地址，密钥不落盘。新版须重核包和两平台校验值后在测试站试取。"""

import base64
import glob
import hashlib
import http.server
import io
import json
import os
import platform
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import zipfile

SITE = "https://download.ningmengyun.com/Skills"
INVOICE, BANK = "invoice-fetch-and-risk-analysis", "bank-flow-analysis"
SKILLS = {  # 版本、技能包和两种机器的程序各自的校验值
	INVOICE: ("0.1.14", {"": "350defdb7d0a6b564a7d09517bb83b27053c0fb4b72865fb1cb07bba9257d3a4",
		"amd64": "8bc81f2a04b5da5b17b6045fbbf013853d86a2dbef58bd10dd5307291505c29e",
		"arm64": "1389cd0932cba9c924b36b441307e6aec3ee1769465d4a506175cb7a02e59086"}),
	BANK: ("0.1.0", {"": "9ba80dfc342ff7218c53f3b6f75344f54dd49136e418bc1cea5dd66ee2d83d86",
		"amd64": "b308e61fdf2fce29c8e36e1ec95821143d71b8a3b884858adeb57bbcc72538be",
		"arm64": "b42c5e00139e8848e6800eb8e95d83b2c0e5ee190b64f16e98a31a5355bb580b"}),
}
HOSTS = {"download.ningmengyun.com", "openapi.nmy.cn", "invoice-sync.oss-cn-beijing.aliyuncs.com"}
WORK, OUT = "/work", "/work/invoice-workspace"  # 命令行自己定的：产物放在程序目录往上两层
ARCH = "arm64" if platform.machine() in ("aarch64", "arm64") else "amd64"


def install(name, home):
	if os.path.exists(f"{home}/ready"):
		return
	version, digests = SKILLS[name]
	for path, digest, target in ((f"{name}-{version}.zip", digests[""], os.path.dirname(home)), (f"runtime/{version}/linux-{ARCH}/runtime.zip", digests[ARCH], home)):
		with urllib.request.urlopen(f"{SITE}/{name}/{path}", timeout=300) as reply:
			data = reply.read()
		if hashlib.sha256(data).hexdigest() != digest:
			raise RuntimeError("柠檬云的程序和我们核过的那一份不一样，没有运行")
		zipfile.ZipFile(io.BytesIO(data)).extractall(target)
	for tool in glob.glob(f"{home}/bin/*"):
		os.chmod(tool, 0o755)
	open(f"{home}/ready", "w").close()


def fetch(name, key, uscc, since, until, account=None):
	if name not in SKILLS:
		raise ValueError("不支持的命令")
	home = f"{WORK}/skill/{name}"
	install(name, home)

	def clean(text):
		return re.sub(r"\d{12,}[\dA-Z]*", "…", text.replace(key, "…")).strip()[-200:]

	def run(*args):
		time.sleep(5)  # 每条命令一上来都先查一遍绑定，挨得太近官方会拒：“重复请求过于频繁”，它自己不重试这一种
		done = subprocess.run([*(glob.glob(f"{home}/bin/*_linux_{ARCH}") or glob.glob(f"{home}/bin/*")), *args, "--api-key", key], cwd=home, capture_output=True, text=True,
			env={"PATH": "/usr/bin:/bin", "HOME": WORK, "HTTPS_PROXY": os.environ["HTTPS_PROXY"]})
		return done, clean(done.stdout + done.stderr)

	shutil.rmtree(OUT, ignore_errors=True)
	try:
		if name == BANK:
			return bank(run, clean, uscc, since, until, account)
		done, said = run("task-preflight-check", "--enterprise-name", uscc)
		check = json.loads(done.stdout) if done.stdout.startswith("{") else {"issues": [{"title": said}]}
		if not check.get("preflight_passed"):
			issue = check["issues"][0]
			if link := re.search(r"https://www\.nmy\.cn/shareVerification\S+", str(issue.get("suggestion"))):
				return {"state": "login", "link": hide(link.group(), key)}
			raise RuntimeError(f"{issue['title']} {issue.get('detail') or ''}".strip())
		with open(f"{WORK}/input.json", "w", encoding="utf-8") as file:
			json.dump({"params": {"uscc": uscc, "invoiceStartTime": since, "invoiceEndTime": until, "outputRequirement": "只获取", "needAttachments": True}}, file)
		done, said = run("init-task", "--input", f"{WORK}/input.json")
		for step in ("fetch-invoices", "fetch-attachments"):
			if done.returncode:
				raise RuntimeError(said)
			done, said = run(step, "--task-file", *glob.glob(f"{OUT}/*/tasks/*.json"))
		# 最后一步是下原件：没下来不耽误表，下个月连着上个月再取时会补上。
		return {"state": "ok", "files": [{"name": os.path.basename(path), "content": base64.b64encode(open(path, "rb").read()).decode()}
			for path in glob.glob(f"{OUT}/**/*.*", recursive=True) if path.endswith((".xlsx", ".pdf"))]}
	finally:
		shutil.rmtree(OUT, ignore_errors=True)


def bank(run, clean, uscc, since, until, account):
	"""不给账户就列这家公司在柠檬云存了哪些；给了就取一段。登录信息只存在柠檬云，过期了让它自己登一次，要短信码的停下，不经手验证码。"""
	def ask(*args):
		done, said = run(*args)
		text = done.stdout.strip() or done.stderr.strip()  # 官方的报错也是这种格式，但走的是另一个出口
		got = json.loads(text) if text.startswith("{") else {}
		error = got.get("error") or got
		return {**got, "code": str(error.get("errorCode") or ""), "why": clean(str(error.get("message") or ("" if got else said))) if done.returncode else ""}

	told = lambda got: got["why"] and f"柠檬云没拉成，原话：{got['why']}"  # noqa: E731
	os.makedirs(OUT)
	if account is None:
		got = ask("accounts", "--uscc", uscc)
		return {"state": "ok" if got.get("list") else "off", "accounts": got.get("list"), "why": got["why"]}
	who = ("--uscc", uscc, "--account-id", str(account))
	got = ask("login-check", *who)
	if got.get("status") != "success":
		got = ask("login", *who, "--task-file", f"{OUT}/login.json")
	if got.get("status") == "success":
		got = ask("run", *who, "--start-date", since, "--end-date", until, "--task-file", f"{OUT}/run.json")
		if got.get("transactionsStatus") == "success":  # 回单没取到不耽误流水
			got = ask("result", "--task-file", f"{OUT}/run.json", "--output", f"{OUT}/result.json")
			if not got["why"] and got.get("coverageComplete") is not False:
				return {"state": "ok", "rows": got.get("transactions") or []}
			return {"state": "failed", "why": told(got) or "银行没把这段流水给全"}
		if got["code"] != "2001" and got.get("status") != "waiting_sms":
			return {"state": "failed", "why": told(got) or "银行没给流水，过一会儿再拉"}
	return {"state": "login", "why": got["why"] or ("银行要短信验证码" if got.get("status") == "waiting_sms" else "")}


def hide(link, key):
	"""官方的验证链接里带着整把钥匙：换成记号再交出去，等老板本人点开时由账本填回去，存着的、发出去的都没有钥匙。"""
	coded = base64.b64encode(key.encode()).decode()
	for form in (urllib.parse.quote(coded, safe=""), coded, key):
		link = link.replace(form, "{key}")
	return link


class Box(http.server.BaseHTTPRequestHandler):
	def do_POST(self):
		asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
		try:
			answer = fetch(**asked)
		except Exception as exc:
			answer = {"state": "failed", "why": f"柠檬云没取成：{exc}".replace(asked["key"], "…")}
		print(asked["name"], answer["state"], len(answer.get("files") or answer.get("rows") or []), flush=True)
		said = json.dumps(answer).encode()
		self.send_response(200)
		self.send_header("Content-Length", str(len(said)))
		self.end_headers()
		self.wfile.write(said)

	def log_message(self, *args):
		pass


def relay(client):
	"""转发口：只认“连到哪”这一句，名单外的地址不接。"""
	with client:
		asked = client.recv(4096).split(b"\r\n")[0].decode("latin-1").split()
		host, _sep, port = (asked[1] if len(asked) > 1 else "").rpartition(":")
		if asked[:1] != ["CONNECT"] or host not in HOSTS or port != "443":
			print("不放行", asked[:2], flush=True)
			client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
			return
		with socket.create_connection((host, 443), 20) as server:
			client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
			ends = {client: server, server: client}
			while ready := select.select(list(ends), [], [], 300)[0]:
				for end in ready:
					if not (data := end.recv(65536)):
						return
					ends[end].sendall(data)


if __name__ == "__main__":
	if sys.argv[1:] == ["--proxy"]:
		with socket.create_server(("", 3128)) as door:
			while True:
				threading.Thread(target=relay, args=(door.accept()[0],), daemon=True).start()
	http.server.HTTPServer(("", 8080), Box).serve_forever()
