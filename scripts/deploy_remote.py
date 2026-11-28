"""scripts/deploy_remote.py — 一键部署到阿里云服务器。

用法（密码不进命令行、不进聊天记录）：

    $env:DEPLOY_PASS = "你的服务器密码"
    python scripts/deploy_remote.py

做四件事：
    ① 本地 git archive 打包（只含已提交内容）
    ② SFTP 上传到 /root/
    ③ 服务器上解压 → 复用旧 .env → docker compose up -d --build
    ④ 轮询 /health，确认新版本生效

为什么不用 ssh/scp 命令：
    Windows 上 OpenSSH 客户端的参数与 Linux 有差异，且密码交互无法自动化。
    paramiko 可以在不暴露密码到命令行的前提下完成全流程。

一个已知的坑（PROGRESS.md 记过）：
    nohup ... & 会让 exec_command 等 stdout 关闭而卡死。
    这里用 get_pty=True + 分块读，避免这个问题。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import paramiko

HOST = "47.93.237.92"
USER = "root"
PORT = 22
REMOTE_DIR = "/root/kb-agent-v3"
LOCAL = Path(__file__).resolve().parent.parent
ZIP = LOCAL / "kb-agent.zip"

# 服务器上要保留的东西（.env 里有 API Key 和口令，不能覆盖）
# 不只写死路径：旧目录名可能不是 kb-agent，运行时用 find 兜底


def step(n: int, msg: str) -> None:
    print(f"\n[{n}/5] {msg}")


def run(client: paramiko.SSHClient, cmd: str, *, timeout: int = 1800, quiet: bool = False) -> tuple[int, str]:
    """执行远端命令并实时打印。返回 (exit_code, 尾部输出)。"""
    chan = client.get_transport().open_session()
    chan.get_pty()
    chan.exec_command(cmd)
    buf: list[str] = []
    while True:
        if chan.recv_ready():
            chunk = chan.recv(4096).decode("utf-8", "replace")
            buf.append(chunk)
            if not quiet:
                sys.stdout.write(chunk)
                sys.stdout.flush()
        if chan.exit_status_ready() and not chan.recv_ready():
            break
        time.sleep(0.1)
    code = chan.recv_exit_status()
    chan.close()
    return code, "".join(buf)


def main() -> int:
    pwd = os.environ.get("DEPLOY_PASS")
    if not pwd:
        print("✗ 先设置密码：$env:DEPLOY_PASS = \"你的服务器密码\"")
        return 1

    # ---------------------------------------------------------------- ① 打包
    step(1, "本地打包（git archive，只含已提交内容）")
    if ZIP.exists():
        ZIP.unlink()
    r = subprocess.run(
        ["git", "archive", "--format=zip", "-o", str(ZIP), "HEAD"],
        cwd=LOCAL, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if r.returncode != 0:
        print(f"✗ git archive 失败: {r.stderr[:300]}")
        return 1
    size_mb = ZIP.stat().st_size / 1024 / 1024
    print(f"  ✓ {ZIP.name}  {size_mb:.1f} MB")

    # 确认没把个人简历打进去
    listing = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", "HEAD"],
        cwd=LOCAL, capture_output=True, text=True, encoding="utf-8", errors="replace",
    ).stdout
    if "online-resume.html" in listing:
        print("  ⚠ 警告：online-resume.html 在 HEAD 里，会被打包！")
    else:
        print("  ✓ 确认不含 online-resume.html")

    # ---------------------------------------------------------------- ② 上传
    step(2, "SFTP 上传")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(HOST, port=PORT, username=USER, password=pwd,
                   timeout=20, banner_timeout=20, auth_timeout=20,
                   look_for_keys=False, allow_agent=False)
    sftp = client.open_sftp()
    remote_zip = f"/root/{ZIP.name}"
    sftp.put(str(ZIP), remote_zip)
    sftp.close()
    print(f"  ✓ 已上传到 {remote_zip}")

    # ---------------------------------------------------------------- ③ 解压 + 保留 .env
    step(3, "服务器上解压并保留旧 .env")
    # 服务器没有 unzip，用 python3 -m zipfile 解（zipfile 是标准库，一定有）
    cmd3 = (
        f"rm -rf {REMOTE_DIR} && mkdir -p {REMOTE_DIR} && "
        f"python3 -m zipfile -e {remote_zip} {REMOTE_DIR}/ && "
        f"echo '--- 解压后根目录 ---' && ls -1 {REMOTE_DIR} | head -15 && "
        f"echo '--- 关键文件检查 ---' && "
        f"for f in docker-compose.yml Dockerfile requirements.txt; do "
        f"[ -f {REMOTE_DIR}/$f ] && echo \"  OK $f\" || echo \"  MISSING $f\"; done && "
        f"echo '--- 找旧 .env ---' && "
        f"find /root /opt /srv /home -maxdepth 4 -name .env -type f 2>/dev/null "
        f"| grep -v '{REMOTE_DIR}' | head -5 || echo '  (none found)'"
    )
    code, out = run(client, cmd3, timeout=180)
    if code != 0:
        print(f"✗ 解压失败（exit={code}）")
        client.close()
        return 1

    # 从输出里解析出候选 .env 路径
    candidates = [
        ln.strip() for ln in out.splitlines()
        if ln.strip().endswith("/.env") and REMOTE_DIR not in ln
    ]
    if not candidates:
        print("\n✗ 服务器上找不到任何旧 .env")
        print("  请先告诉我旧目录在哪，或手动在服务器上放好 /root/kb-agent-v3/.env")
        print("  所需字段：LLM_API_KEY / LLM_BASE_URL / LLM_MODEL_ID / ACCESS_TOKEN")
        client.close()
        return 1

    env_src = candidates[0]
    print(f"\n  候选 .env：{candidates}")
    print(f"  使用：{env_src}")

    # 复制并校验关键字段
    # 用 % 格式化而不是 f-string / .format()：后两者都会把 shell 里的 ${k} 当占位符
    env_check = (
        "cp %(src)s %(dst)s/.env && echo '--- .env 字段检查 ---' && "
        "for k in LLM_API_KEY LLM_BASE_URL LLM_MODEL_ID ACCESS_TOKEN; do "
        "v=$(grep -E \"^${k}\\s*=\" %(dst)s/.env | head -1); "
        "if [ -n \"$v\" ] && ! echo \"$v\" | grep -qE '=\\s*$'; then echo \"  OK ${k}\"; "
        "else echo \"  EMPTY_OR_MISSING ${k}\"; fi; done"
    ) % {"src": env_src, "dst": REMOTE_DIR}
    code, out = run(client, env_check, timeout=60)
    if "EMPTY_OR_MISSING" in out:
        print("\n⚠ .env 里有空字段，服务可能起不来（尤其 LLM_API_KEY）")
        print("  先继续构建，起来后如果 /health 报错，再补 .env 重启")


    # ---------------------------------------------------------------- ④ 构建并启动
    step(4, "先停同名旧项目，再 docker compose up -d --build")
    # 为什么要自动停旧项目：
    #   docker-compose.yml 里的 container_name 是写死的（kb-agent / kb-qdrant / kb-redis），
    #   从 v3 部署到 v4 时，旧目录的容器还占着这些名字，新项目会直接报
    #   "Conflict. The container name /kb-qdrant is already in use"。
    #   这里通过容器的 compose 标签找到旧项目目录，逐个 down，只停“不属于当前目录”的。
    stop_old = (
        "for c in kb-agent kb-qdrant kb-redis; do "
        "if docker ps -a --format '{{.Names}}' | grep -qx $c; then "
        "proj=$(docker inspect $c --format \"{{index .Config.Labels 'com.docker.compose.project.working_dir'}}\" 2>/dev/null); "
        "if [ -n \"$proj\" ] && [ \"$proj\" != \"%(dst)s\" ]; then "
        "echo \"  停旧项目: $proj\"; "
        "(cd \"$proj\" && docker compose down 2>&1 | tail -3); "
        "fi; fi; done; echo '  旧项目清理完成'"
    ) % {"dst": REMOTE_DIR}
    code, out = run(client, stop_old, timeout=180)
    if code != 0:
        print("  ⚠ 停旧项目时有报错，继续尝试启动")

    step(4, "docker compose up -d --build（首次 10-25 分钟，请耐心等）")
    # 注意：数据目录必须存在。.gitignore 里有 data/，git archive 不会打包它，
    # 容器里 sqlite 会报 "unable to open database file"。这里先从旧目录搬一次。
    prep_data = (
        "mkdir -p {dst}/data && "
        "OLD=$(find /root /opt /srv /home -maxdepth 3 -type d -name data 2>/dev/null "
        "| grep -v '{dst}' | head -1); "
        "if [ -n \"$OLD\" ] && [ -z \"$(ls -A {dst}/data 2>/dev/null)\" ]; then "
        "cp -an \"$OLD\"/. {dst}/data/ 2>&1 | head -3; echo \"  已从 $OLD 搬数据\"; "
        "else echo '  data 目录已有内容或找不到旧数据，跳过'; fi"
    ).format(dst=REMOTE_DIR)
    code, out = run(client, prep_data, timeout=120)
    if code != 0:
        print("  ⚠ data 目录准备有报错，继续")

    cmd4 = (
        f"cd {REMOTE_DIR} && "
        f"docker compose up -d --build 2>&1 | tail -40 && "
        f"echo '--- 容器状态 ---' && docker compose ps"
    )
    code, out = run(client, cmd4, timeout=2400)
    if code != 0:
        print(f"\n✗ 构建失败（exit={code}），看上面的日志")
        client.close()
        return 1

    # ---------------------------------------------------------------- ⑤ 等 health
    step(5, "轮询 /health，确认新版本生效（最多等 3 分钟）")
    for i in range(18):
        time.sleep(10)
        code, out = run(
            client,
            "curl -s --max-time 5 http://127.0.0.1:8000/health || echo 'NOT_READY'",
            timeout=20, quiet=True,
        )
        body = out.strip()
        if "NOT_READY" not in body and '"status"' in body:
            print(f"  ✓ 第 {(i + 1) * 10} 秒拿到 health：")
            print(f"    {body}")
            has_redis = "redis" in body.lower() or "rate_limit" in body.lower()
            has_mcp = "mcp" in body.lower()
            print(f"    Redis 字段: {'✓' if has_redis else '✗ 没有'}")
            print(f"    MCP 字段:   {'✓' if has_mcp else '✗ 没有'}")
            client.close()
            return 0
        print(f"  … 第 {(i + 1) * 10} 秒仍未就绪")

    print("✗ 3 分钟内 health 没起来，去服务器上 docker compose logs app 看")
    client.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
