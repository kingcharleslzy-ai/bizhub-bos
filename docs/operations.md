# 运维与灾备手册（Operations）

所有运维命令均在已核验的 Ubuntu 24.04（x86_64）目标主机、固定版本检出目录内执行。`bizhubctl status` 与 `bizhubctl preflight` 为只读检查；其余变更命令均需 `root` 权限并自动获取 `/run/bizhubctl.lock` 互斥锁，需要审批令牌的操作必须传入精确审批字符串。

---

## 第 0 步：开放业务、每晚备份与按需恢复演练

新装完的站点处于样板保护态（`GET /backup-status.json` 返回 `site_stage: "new_install"`），能看页面和运行状态，登录和录入锁住。**开放业务只要管理员显式批准一次，不以异地备份或恢复演练为前提。**

### 1. 管理员显式开放业务

```bash
sudo ./bizhubctl restart --open-business --approve open-business:CURRENT_PLAN_HASH
```

这一条命令会：

- 把站点切到 `site_stage: "live"`，登录、录入、外部助手钥匙随即可用；
- 自动写入并启用每晚本机备份定时器（`/etc/systemd/system/bizhub-backup.service` 与 `bizhub-backup.timer`，每天凌晨 2:30 左右运行 `bizhubctl backup --label scheduled`）。若这两个文件已由运维自己写过（文件开头没有 `# Managed by bizhubctl` 标记），安装器不改它们；
- 给新站 72 小时宽限：`grace_until` 写进安装状态并在 `/backup-status.json` 显示，重启、升级都不会重置。宽限内不出备份红条。

`sample` 样板和未签名演练计划不能开放业务。

### 2. 备份：本机每晚自动，配了异地就双备

每次 `bizhubctl backup`（定时或手动）都先停写做一份一致的完整备份集，放在本机 `/var/backups/bizhub/local/`（目录 `0700`，默认保留最近 7 份）。备份集就是 ERPNext 官方 `bench backup --with-files` 的数据库与附件文件，外加企业参数包、持久会话库和清单，必要时可用官方 `bench restore` 还原。

想换目录或保留份数，写一个仅 `root` 可读的 `/etc/bizhub/backup.env`：

```ini
LOCAL_BACKUP_DIR=/mnt/backup-disk
LOCAL_BACKUP_KEEP=14
```

（实际备份放在 `LOCAL_BACKUP_DIR/local/` 子目录，安装器只清理这个子目录里的旧备份。）

**自己电脑上也留一份**：管理员在电脑上打开网页，“设置 → 备份和版本 → 下载到自己电脑”，点“做一份”，做好后把“账本”“附件”“公开图片”三个文件都下载下来，放在同一个目录。做的时候大家照常用。这份能把账和附件还原回来；网页上填过的钥匙要重新填。里面是全公司的账，别放在公用电脑和网盘上。

**本机备份防不了整机损坏**，所以建议再配异地加密仓库。在目标机安装发行版自带 `restic`，准备独立故障域的 S3 HTTPS、SFTP、REST HTTPS 或 rclone 远端（同机目录不算异地；密码与访问凭据另存离线副本，严禁放进代码检出目录、容器卷或命令行参数）。以 `root` 创建权限 `0600` 的 `/etc/bizhub/restic.env` 与独立密码文件（`0600`）：

```ini
RESTIC_REPOSITORY=sftp:backup@vault.example.org:/srv/offsite/example
RESTIC_PASSWORD_FILE=/etc/bizhub/offsite-password
RECOVERY_OWNER=operations
FAILURE_DOMAIN=independent-vault
RETENTION=30-days
```

（若使用 S3 对象存储，填写 `s3:https://objects.example.org/bucket/site` 并在同文件配置 `AWS_ACCESS_KEY_ID` 与 `AWS_SECRET_ACCESS_KEY`。）

用 SFTP 的，先让服务器的 `root` 能不输密码登上那台备份机：`sudo ssh-keygen -t ed25519` 生成钥匙，把 `/root/.ssh/id_ed25519.pub` 那一行加到备份机，再运行一次 `sudo sftp backup@vault.example.org`，问认不认这台机器时回 `yes`。

新仓库要初始化一次，以后每次备份都会再加密上传一份到异地：

```bash
sudo sh -c 'set -a; . /etc/bizhub/restic.env; restic init'
```

`restic.env` 和密码文件另抄一份放在别处，搬机器要用；密码丢了，异地备份谁也打不开。手动跑一次看结果：

```bash
sudo ./bizhubctl backup
sudo ./bizhubctl status
```

### 3. 三个状态分开看，备份断了只提醒、不拦写

`bizhubctl status` 的 `backup` 段和 `/backup-status.json` 把三件事分开显示：

| 字段 | 意思 |
| --- | --- |
| `local_backup` | 本机备份完成没有（`ok` / `failed` / `never`）、最近一次成功时间、保留份数 |
| `offsite_backup` | 异地已上传没有（`ok` / `failed` / `not_configured`）、最近一次成功时间 |
| `restore_drill` | 恢复演练做过没有（`verified` / `never`）、时间和方式 |

新站宽限过后，异地备份 72 小时没有成功（包括一直没配），或本机备份失败、超过 48 小时没成功时：

- `/backup-status.json` 的 `alerts` 列出原因、`alert_message` 给出大白话提示，管理页顶上照这句话挂一条；没配异地备份的只说还没配，配了没成功或本机没成功的，`status` 才变为 `"failed"`；
- 定时备份会给值班台落一条“备份提醒”待办（同一提醒未关闭前不重复落）；
- **记账、收群消息和值班台照常工作，不拦写。**

修好备份后再跑一次 `sudo ./bizhubctl backup`，提醒自动消失。

### 4. 恢复演练：管理员按需运行

恢复演练不是开业前提，客户想确认“备份真能拉回来”时随时可以做（二选一）：

- **单机同机隔离演练**：空闲内存 `MemAvailable ≥ 2.5 GiB` 时在正式机执行：
  ```bash
  sudo ./bizhubctl verify-offsite-drill
  ```
  命令从异地加密 `restic` 仓库拉回最新快照，在无固定容器名、纯内网、零端口映射、零挂载正式卷的临时三容器环境（`db` + `redis-cache` + `erp`）内完整还原，核对核心单据与总账库存表、附件摘要、表结构、企业参数包、持久会话库及加密凭据可解与换钥回读，随后销毁临时环境（正式站不停机）。成功后结果自动记进 `restore_drill`，命令输出里的 `guide` 是给客户看的结果说明：**它只证明异地备份拉得回来，不等同第二台独立机器接管。**
- **双机异机演练**：在另一台干净主机准备相同版本与公司计划，从异地仓库拉取快照完整还原（后台工人先不启动，正式接管以后才开）：
  ```bash
  sudo ./bizhubctl restore --plan /tmp/recovery.json --snapshot SNAPSHOT_ID \
    --approve restore:TARGET_PLAN_HASH:SNAPSHOT_ID
  ```
  还原主机核对完账本、附件、企业参数包、定制镜像包与持久会话库并重签服务钥匙后，保持在 `recovered_paused` 暂停隔离态，并把演练回执上传到异地仓库。

老版本的 `sudo ./bizhubctl restart --accept-drill RECEIPT_ID --approve activate:CURRENT_PLAN_HASH:RECEIPT_ID` 仍可用：它记下演练回执并开放业务，效果等同于先演练再 `--open-business`。

> **灾难接管硬边界**：`same_host_isolated` 回执绝不能用于 `restart --promote-recovery` 灾备接管。真正的整机故障切换必须在第二台独立恢复主机上，先物理隔离故障原机、核清时间窗口差异后，显式执行（每晚备份的定时器会一并配好）：
> `sudo ./bizhubctl restart --promote-recovery --approve promote-fenced-reconciled:TARGET_PLAN_HASH:SNAPSHOT_ID`

（在合成样板环境上，`backup --rehearsal`、`restore --rehearsal` 与 `verify-offsite-drill --rehearsal` 仅用于本地沙盒演练，不能开放真实业务。）

<a id="local-restore"></a>

### 5. 只有本机备份时怎么恢复

误删数据、账被弄乱，但机器还在，用每晚的本机备份就能回到备份那一刻。**备份之后录的单子会没有**，先把它们记下来，恢复后补录。
整台机器坏了用不了这一节，要靠异地备份，照下面第 6 节。

在服务器上按顺序运行，约一分钟：

```bash
# 1. 看有哪些备份，挑一份（目录名带日期时间），下面用它代替“备份目录”
sudo ls -1 /var/backups/bizhub/local/
B=/var/backups/bizhub/local/备份目录

# 2. 查出站点名和数据库管理员口令（只在本机用，不要抄到别处）
SITE=$(sudo sed -n 's/^ERPNEXT_SITE=//p' /etc/bizhub/compose.env)
PW=$(sudo sed -n 's/^DB_ROOT_PASSWORD=//p' /etc/bizhub/secrets.env)

# 3. 先停住会写账的服务，后台工人也一起停
S=$(sudo docker ps --format '{{.Names}}' | grep -E '^bizhub-(edge|runtime|erp-scheduler|erp-worker|generic-worker|cloud-duty)$')
sudo docker stop $S

# 4. 用账本自带的官方恢复命令还原数据库和附件
sudo docker cp "$B/erp" bizhub-erp-backend:/tmp/restore
sudo docker exec -e SITE="$SITE" -e PW="$PW" bizhub-erp-backend bash -c '
  cd /home/frappe/frappe-bench && bench --site "$SITE" restore /tmp/restore/*-database.sql.gz \
    --with-public-files "$(ls /tmp/restore/*-files.tar | grep -v private)" \
    --with-private-files "$(ls /tmp/restore/*-private-files.tar)" \
    --db-root-password "$PW"'
sudo docker exec -u root bizhub-erp-backend rm -rf /tmp/restore

# 5. 重新打开，核对，再做一份新备份
sudo docker start $S
sleep 60   # 等各服务起来，马上核对会报“没就绪”
sudo ./bizhubctl verify
sudo ./bizhubctl backup
```

第 4 步报错时，不要继续录单，保留现场并联系技术支持；备份目录没有被改动，可以重来。

<a id="keys-after-restore"></a>

### 6. 搬到新机器，照着做

旧机器坏了，或者想换一台，都是这几步。前提是配过异地备份；备份放了多久都能用，只是那以后录的单要补录。

1. **旧机器还能开的**：先运行一次 `sudo ./bizhubctl backup`，记下最后打印的 `snapshot`（64 位备份编号），再用[升级第 2 步](#generic-upgrade)那段把装机参数打印出来抄下。然后把旧机器关掉。
2. **新机器装 Docker 和 `restic`**（`sudo apt-get install -y docker.io docker-compose-v2 docker-buildx restic`），取**和旧机器同一版**的安装目录，不要先装系统。
3. **放好异地备份的两个文件**：把另存的 `restic.env` 和密码文件放回 `/etc/bizhub/`，都归 `root`、权限 `0600`。用 SFTP 的，照第 2 节让新机器的 `root` 也能登上备份机。试连并看备份编号，旧机器坏了的在这里找，标着 `bizhub`、日期最近的那份：

   ```bash
   sudo sh -c 'set -a; . /etc/bizhub/restic.env; restic snapshots --json --tag bizhub' \
     | python3 -c 'import json,sys; [print(s["time"][:16], s["id"]) for s in json.load(sys.stdin)]'
   ```

4. **出计划，恢复**。参数照**第一次装的时候**那样填：公司全称、代号、管理员登录名都要一样；当时没域名就先不填域名。填错了会停下来写明哪里不一样，改了重来就行。

   ```bash
   sudo ./bizhubctl plan （装机时的那些参数） --output /tmp/recovery.json
   sudo ./bizhubctl restore --plan /tmp/recovery.json --snapshot 备份编号 --approve restore:计划校验码:备份编号
   ```

5. **接管**。确认旧机器已经停了：新机器一接管就会用同一把钥匙去连，两台同时连会抢消息。再把恢复完打印的那一行 `sudo ./bizhubctl restart --promote-recovery …` 照抄运行。每晚备份会一起配好。
6. **打开定时任务和发信**。接管以后这两样还是停着的，没做这一步，邮箱不收信，每天的提醒和核对也不跑：

   ```bash
   SITE=$(sudo sed -n 's/^ERPNEXT_SITE=//p' /etc/bizhub/compose.env)
   sudo docker exec bizhub-erp-backend bash -c "cd /home/frappe/frappe-bench && bench --site $SITE scheduler resume && bench --site $SITE enable-scheduler && bench --site $SITE set-config -p mute_emails 0"
   sudo docker restart bizhub-erp-scheduler bizhub-erp-worker
   ```

7. **核对**。原来的账号密码照用；换过网址的，照[换成有域名](#add-domain)再换一次。网页上填的钥匙跟着账本回来了，不用重填，勾过的群也还在；到“定制 → 连接器”看每一行连上没有。写在旧机器配置文件里的钥匙不在备份里，要重新填。

接了微信群的多一步：企业微信只认登记过的服务器地址。点“更换”，把新的服务器地址登记到企业微信后台，公钥不用换。

### 7. 老装机升级

已经开放过业务的老站点升级到本版后：不会被重新锁住（以前异地备份租约过期导致的只读降级整段取消）；若还没有每晚定时器会自动补上；已有的演练回执显示为 `restore_drill: verified`。老站点没有宽限期，异地备份超过 72 小时没成功会直接出提醒。

旧版上还没点完的“只给建议”收件，升级后没有确认入口，请重发一次，或在“要你处理”里点“重读”。

升级前请先把停着的付款、收款卡答完：旧卡上的付款方式是升级前读的，升级后再答，微信、支付宝付的会从银行户出。

---

<a id="address-changed"></a>

## 服务器地址变了，页面打不开

按内网地址安装的，路由器给机器换了地址以后，页面就打不开。`sudo ./bizhubctl status` 的 `gateway_problem` 会写明安装时填的地址已经不是这台机器的了。

- **最省事**：在路由器里把原来的地址固定分给这台机器，再运行 `sudo docker start bizhub-edge`。
- **必须换新地址**：用和安装时同样的参数（忘了的，用[升级第 2 步](#generic-upgrade)那段打印出来）重新出一份计划，只把 `--bind-address` 改成新地址，再按打印的校验码批准：

  ```bash
  sudo ./bizhubctl plan （安装时的那些参数，--bind-address 写新地址） --output /tmp/bizhub-next-plan.json
  sudo ./bizhubctl update --plan /tmp/bizhub-next-plan.json --approve EXACT_PLAN_HASH
  ```

  换好以后，告诉同事新网址。账和附件都不受影响。

<a id="add-domain"></a>

## 先没域名装好的，换成有域名

不用重装。账、附件、账号和密码都不变，只换打开的网址；换的时候会短暂停站。

1. 在域名商那里把域名指到这台服务器，国内服务器先办好备案。
2. 在服务器上装好 HTTPS 入口（如 Caddy），照 [`deploy/Caddyfile.example`](../deploy/Caddyfile.example) 改成自己的域名和允许进来的地址。
3. 用[升级第 2 步](#generic-upgrade)那段把装机时的参数打印出来，只改访问方式、监听地址和域名这三项，别的照抄，再按打印的校验码批准：

   ```bash
   sudo ./bizhubctl plan --access domain --bind-address 127.0.0.1 --hostname 你的域名 （其余参数照抄） --output /tmp/bizhub-next-plan.json
   sudo ./bizhubctl update --plan /tmp/bizhub-next-plan.json --approve EXACT_PLAN_HASH
   ```

4. 用新网址打开，拿原来的账号密码登录。各人要重新登录一次；连着的外部 AI 把网址换成新的再连一次。

要换另一个域名，或者换回没有域名，也是这几步：没有域名的写 `--access loopback --bind-address 127.0.0.1`，不写 `--hostname`。
换过网址的站，以后搬到新机器恢复备份，出计划时先照**第一次装的时候**那样填（当时没域名就先不填），恢复好了再照这几步换。

---

## 外部智能助手钥匙、企业纯数据参数与离线故障草稿

### 1. 原生账号 API 钥匙签发与吊销（`bizhubctl ai-access`）

无需在终端或聊天框暴露登录密码，按需为标准 ERPNext 管理员/开发者账号（默认取站点管理员，也可通过 `--user` 指定具体账号）签发或吊销 `0600` 原生 API 钥匙文件（`~/.config/bizhub/ai-token.secret`）：

```bash
sudo ./bizhubctl ai-access issue --owner ubuntu
sudo ./bizhubctl ai-access status
sudo ./bizhubctl ai-access revoke --owner ubuntu
```

远程办公电脑也可由管理员登录网页本人会话调用 `POST /api/method/bizhub_ai_access`（或在 ERPNext 用户设置页生成 API Key）单次保存钥匙。开放业务后，管理员/开发者账号拥有全权，普通员工账号天然受其 ERPNext 角色权限约束；改重大配置或大批量导入前建议先执行一次 `sudo ./bizhubctl backup`。

### 2. 企业纯数据参数增量更新（`bizhubctl set-profile`）

无需打包代码镜像即可登记日常表单选填自定义栏（`customFormFields`）、同源扩展视图目录（`customViews`）或总管只读问答术语（`customGlossary`，上限 4,000 字）：

```bash
sudo ./bizhubctl set-profile /path/to/profile-patch.json
```

命令在 Python 内严格校验纯数据结构（拒绝任何密钥、令牌或内部状态键 `live_books`），与现值增量合并后通过 `frappe.installer.update_site_config` 写回并清理缓存。网页上要等一分钟再刷新才看得到。

另有两个可选开关（不写就和以前完全一样）：

- `enabledBlocks`：要显示的业务块名单，例如 `["sales_settlement", "hr"]`；不写等于全部显示，写 `null` 恢复全部显示。名单里**明确有 `hr`** 时，会顺带装上镜像自带的 ERPNext 官方人事应用 `hrms`（请假、排班、报销）；之后再把 `hr` 去掉只是不显示，已装的人事应用和数据不会卸掉。
- `scanDirectSubmit`：手机扫码办事是否直接提交，`true` 或 `false`；不写按 `false`（只出草稿，等人确认）。

### 3. 通用底座纯白名单离线故障草稿（`bizhubctl report-bug`）

```bash
sudo ./bizhubctl report-bug --module procurement --error-class ValueError --location bizhubctl:1200
```

命令 `100%` 不联网，仅根据受控模块枚举、异常类名、通用代码相对路径行号与公开镜像摘要在 `/var/lib/bizhub/bug-drafts/` 生成本地 Markdown 草稿，经脱敏扫描确认零敏感类别后供企业所有人审阅复制。

---

## 客户私有扩展包离线叠层（`bizhubctl custom`）

用于承载自定义查询报表、轻量事件钩子、极少数自定义单据及 `/ext/<slug>` 同源行业专属页面（数据库是 `Custom Field`、`Property Setter`、`Print Format` 的唯一正本，严禁在包内放 `fixtures/`）：

```bash
sudo ./bizhubctl custom init
sudo ./bizhubctl custom test
sudo ./bizhubctl custom apply
sudo ./bizhubctl custom rollback
```

- **`custom init`**：拷贝 `examples/customer-pack/` 标准骨架至 `/etc/bizhub/customer-pack/`，若站内已有 `bizhub_profile_pack` 则自动合并保留现值。
- **`custom test`**：核验宿主机空闲内存 `MemAvailable ≥ 2.5 GiB` → `docker build --network=none` 一行 `customer_pack.pth` 断网构建 `bizhub-erp-custom:<core12>-<pack12>` → 启动共用三容器临时栈 → 单向灌入正式库栏位结构 → 安装迁移并真跑全部自定义报表 SQL、`/ext/<slug>` 页面控制器及未登录拒绝测试 → 归档镜像至 `/var/lib/bizhub/custom-releases/` 并签发测试回执（正式站 0 秒停机）。
- **`custom apply`**：核验测试回执完全匹配且无在途 `Data Import` → 停写留存持久快照（`/var/lib/bizhub/custom-snapshots/` 保留最近 2 份） → 更新 `/var/lib/bizhub/custom-state.json`（由 `effective_erp_image()` 统一收口全部 6 处镜像身份核验） → **显式运行 `erp-configurator` 刷新并核验 `sites/apps.txt`** → 单迁移容器安装迁移并写回 `bizhub_profile_pack` → 重建启动全部 ERP 容器并回读成本保护锁。
- **`custom rollback`**：停站前先比对表结构摘要——**第一档（表结构未变且无新增自定义单据类型）**无损切回上一版镜像、重刷 `sites/apps.txt` 并保留期间全部新单；**第二档（表结构已变）**在停站前零停机安全拦截并提示按“未录新单恢复持久快照、已录新单向前发修复包”处置。

---

## 通用升级、回退、后台工人与卸载

<a id="generic-upgrade"></a>

### 1. 升级与回退（四档真实边界与持久冻结快照）

**照着做**（在装系统的那台机器上；停站一到两分钟，账、附件、账号、钥匙都留着）：

1. 新版放进新目录，和旧目录并排，旧的先别动。核对校验和：

   ```bash
   cd ~
   git clone --branch v0.10.4 --depth 1 https://github.com/kingcharleslzy-ai/bizhub-bos.git bizhub-bos-v0.10.4
   cd bizhub-bos-v0.10.4
   python3 scripts/verify_checksums.py
   ```

   国内克隆卡住，照[安装说明](install.md#china-download)从加速站取，目录名一样写成 `bizhub-bos-v0.10.4`。

2. 出计划。装的时候填过什么不用记，下面这段会读出来，拼成一条命令打印在屏幕上：

   ```bash
   sudo python3 - <<'PY'
   import json, shlex
   s = json.load(open("/var/lib/bizhub/install-state.json"))
   i, c, r = s["instance"], s["company_profile"], s["instance"]["resource_limits"]
   a = {"access": i["access"], "bind-address": i["bind_address"], "port": i["port"], "hostname": i["hostname"],
        "profile-id": c["profile_id"], "legal-name": c["legal_name"], "display-name": c["display_name"], "brand-mark": c["brand_mark"],
        "timezone": c["timezone"], "currency": c["currency"], "admin-username": s["operator"].removesuffix("@" + i["erpnext_site"]),
        "memory-mib": r["memory_mib"], "swap-mib": r["swap_mib"], "cpu-millicores": r["cpu_millicores"], "pids-limit": r["pids_limit"]}
   line = " ".join(f"--{k} {shlex.quote(str(v))}" for k, v in a.items() if v != "")
   if i["access"] == "private" and i["hostname"] and not i["cookie_secure"]:
       line += " --allow-http-private"
   print("sudo ./bizhubctl plan", line, "--output /tmp/bizhub-next-plan.json")
   PY
   ```

   把打印出来的那条复制下来运行。要开自动读单和值班台的，在末尾多加一项，见[安装说明的“后台工人”](install.md#后台工人)。

3. 升级。`EXACT_PLAN_HASH` 换成上一步最后打印的计划校验码：

   ```bash
   sudo ./bizhubctl update --plan /tmp/bizhub-next-plan.json --approve EXACT_PLAN_HASH
   sudo ./bizhubctl verify
   ```

   先在旁边试升一遍，试成了才停站换。升完用浏览器打开看一眼，再把更新说明里“升级上来的请留意”逐条过一遍。

4. 以后的命令都在新目录里运行，每晚备份也自动改指到新目录。用了几天没问题，旧目录可以删。想退回上一版，也在新目录里运行：

   ```bash
   sudo ./bizhubctl rollback --approve rollback:CURRENT_PLAN_HASH
   ```

`bizhubctl update` 全程持有 `/run/bizhubctl.lock` 排他锁，按以下直线顺序安全推进，并严格按**四档真实边界**处置失败或回退（绝不作做不到的“自动回退”虚承诺）：

1. **停站前隔离预演与持久冻结快照流程**：
   - **前置检查与跨表结构预演**：停站前先核查无在途 `Data Import` 作业；若目标版本涉及底座镜像/表结构变更（或站点激活了 `customer-pack` 需按 `<new_core12>-<pack12>` 重新离线叠层），先在共用三容器临时栈（前置核验 `MemAvailable ≥ 2.5 GiB`、纯内网隔离、子进程超时与 `finally` 彻底销毁）导入现库自定义栏位与属性配置，完整跑通 `bench migrate` 与核心烟测（定制站含真调全部自定义报表 SQL 与 `/ext/<slug>` 页面检查）。
   - **持久受保护冻结快照（`/var/lib/bizhub/update-snapshots/<id>`）**：进入 `freeze` 停写后，先把升级前完整冻结快照（含整库校验摘要、数据库转储、公私附件、站点配置与 `profile_pack.json`、运行时持久卷及激活的定制包归档）落盘至 `/var/lib/bizhub/update-snapshots/<id>`（目录权限 `0700`，带 `manifest.json` 完整性校验，**自动保留最近 2 份完整快照**并清理残缺或更早副本）。
   - **封闭期迁移与放流前内网核验**：切换至目标镜像，**显式运行 `erp-configurator` 刷新并核验 `sites/apps.txt`**，以单次迁移容器执行 `bench migrate`，并在**尚未对外开门放流前**于内部网络完成数据库、账本后端、业务运行时及成本栏保护锁核验；全部绿灯后才解除停写放流，并在状态记录 `traffic_released: true`。

2. **升级与回退四档真实边界**：
   - **第一档（停站前预演或前置检查失败）**：临时栈迁移预演、内存核验或前置检查任一步失败直接返回报错详情，**正式站 0 秒停机、0 状态污染**。
   - **第二档（停写封闭期内迁移或放流前内部健康核验失败）**：此时从未对外放流且封闭停写证明完好，安装器直接调用 `restore_data` 从 `/var/lib/bizhub/update-snapshots/<id>` 还原数据库、`site_config.json`（含 `bizhub_profile_pack`）与旧 `custom-state.json`，切回旧镜像并重跑 `erp-configurator` 刷回 `sites/apps.txt`，重新拉起旧版容器组并通过健康核验后报“升级已中止并已确定性恢复至升级前快照”，后面写明原因。
     **新版已经开起来、体检没过，也走这一档**：这时网页还不能记账，账和升级前一样，安装器把新版重新停干净、还原快照、开回旧版，不会停在维护状态等人。只有已经放行记账、单单后台工人没起来的不退回，免得冲掉新单；照报错处理那个工人就行。
   - **第三档（已放流恢复营业后发现业务瑕疵，且表结构已经变过）**：一旦解除停写恢复营业，**100% 严禁自动倒库**（防止冲掉放流后新录入的业务单据！）。凡表结构已发生演进，`bizhubctl rollback` 与 `bizhubctl custom rollback` 均在 `freeze` 前零停机拒绝自动倒库；此时只允许向前发布修复版本，或由管理员确认放流后确无新录单据再人工显式从备份恢复。
   - **第四档（表结构没变的升级或定制切换）**：`bizhubctl rollback` 把程序换回上一版，账本程序换过的也一起换回去；数据库一个字不动，升级以后新录的单子全部保留，停站十来秒。`v0.9.3`、`v0.9.4`、`v0.9.5`、`v0.10.0`、`v0.10.1`、`v0.10.2`、`v0.10.3` 升到本版，仍以升级时核对的表结构为准。**要用新版的安装目录运行这条命令**，别用旧版目录里的安装器去“升级”回旧版，它不认得新版，会停下来。装了定制包又换过账本程序的，照旧拒绝。`bizhubctl custom rollback` 只切换定制镜像。

3. **受限保护态与人工干预路径**：
   - 若封闭期内检出非预期的外部写入破坏了隔离证明，或自动还原／旧站拉起健康检查自身失败，安装器**绝不谎报已恢复**，会将站点锁定在受限保护态（对外流量保持关闭），报错里的 `next_step` 给出要运行的那一条命令（`sudo ./bizhubctl restart --approve <计划校验码>`，校验码已经填好），并在报错信息及 `/var/lib/bizhub/install-state.json` 的 `update_snapshot_path` 字段输出精确持久快照路径 `/var/lib/bizhub/update-snapshots/<id>`。
   - **还在 `v0.9.5` 或更早、报 `writer did not drain cleanly: bizhub-edge` 的**：做备份时有人开着网页，入口网关被强停了，账没有事。先让入口网关干净地停一次，再照 `next_step` 运行，十来秒就回来：
     `sudo docker start bizhub-edge; sleep 5; sudo docker stop --signal SIGTERM -t 10 bizhub-edge`。`v0.10.0` 起不会再这样。
   - 人工干预步骤：先照 `next_step` 运行那一条；还起不来，再排查宿主机磁盘空间、容器状态或异常写入来源，核验 `/var/lib/bizhub/update-snapshots/<id>/manifest.json` 与异地加密 `restic` 仓库最新快照；如需在全新空白目标机从异地备份恢复，执行 `sudo ./bizhubctl restore --plan <plan.json> --snapshot <RESTIC_64HEX_ID> --approve restore:<PLAN_HASH>:<RESTIC_64HEX_ID>`，恢复核对账本与成本保护锁无误后再运行 `sudo ./bizhubctl verify` 验收。

<a id="generic-workers"></a>

### 2. 后台工人与资源核验

新装默认带上 `channel_intake`、`generic_reader`、`cloud_duty_desk`；没填钥匙时空转，不收外部消息、不调付费模型。空转时合计约占 140 MB 内存。升级沿用原来的选择。要增减在计划里用 `--worker` 指定（另有 `collector`、`health`），各服务号按最小权限独立签发。钥匙怎么填见[安装说明](install.md#接上大模型)。

`bizhubctl status` 与 `bizhubctl verify` 同时核验容器运行状态、`effective_erp_image()` 有效镜像 ID 以及 Linux cgroup v2 的内存、附加交换空间、CPU 与进程数真实上限。

### 3. 卸载（保留全部数据与备份）

`bizhubctl uninstall` 仅停止并移除容器，完整保留 `/etc/bizhub`、`/var/lib/bizhub`、`/var/backups/bizhub` 与命名数据卷；永久销毁数据不在本命令行范围内，须由企业自行按档案留存制度另行决定。

---

## 发布检查与样板公司走查的切换线

本仓的公开检查默认全跑在 GitHub 托管机上：苹果桌面端检查由 `.github/workflows/desktop.yml` 的 `macos-latest` 承担；样板公司走查由 `.github/workflows/release-e2e.yml` 的 `sample-walkthrough` 作业承担（仅在发布标签推送或手动启动时运行，不拖慢日常拉取请求），从零安装 `examples/qingyu-trading` 后运行 `scripts/qingyu_walkthrough.py`，并将截图和对账结果上传为 `qingyu-sample-walkthrough` 附件。

### 1. 什么时候切回自家机器、什么时候切回来

以下两条满足任一条，由正在盯这次检查的人切回自家机器；GitHub 托管机恢复正常后立刻切回默认：

- **排队超过 15 分钟**仍未分配到 GitHub 托管机；
- **连续两次**因 GitHub 托管机本身故障（配额排队超时、宿主机中断等，非代码或依赖错误）失败。

### 2. 怎么切、怎么核它真的切了

- **苹果安装包检查（`desktop.yml`）**：切回自托管机执行 `gh variable set BIZHUB_MACOS_RUNNER --body self-hosted`，恢复后执行 `gh variable delete BIZHUB_MACOS_RUNNER`。外部 Fork 的拉取请求无论变量怎么设都只走 `macos-latest`。详细核验命令见 [桌面端更新合同](desktop-u1-update-contract.md#苹果构建退路与切换线)。
- **样板公司走查（`release-e2e.yml`）**：`release-e2e.yml` 拒绝在共享常驻自托管机上安装，因此退路是在维护者本地一台**一次性空白 Ubuntu 24.04 虚拟机**上用同一份脚本走完，不另写第二份，只换地址和口令：
  1. 开机前先确认宿主机留有足够空闲内存（不低于 4 GB，不挤占他人在跑任务）；
  2. 在该一次性虚拟机内检出同一公开版本，校验 `scripts/verify_checksums.py`，按需安装 `fonts-wqy-zenhei` 与 Playwright，执行 `sudo ./bizhubctl sample init --pack examples/qingyu-trading --sample-root /srv/qy-sample --approve <plan_hash>`；
  3. 用完全相同的 `scripts/qingyu_walkthrough.py` 指向该虚拟机入口运行（`bizhubctl sample init` 站点在 `bizhub-edge` 网络命名空间内指向 `http://127.0.0.1:8080`，已开放业务的测试站直接指向其网址），把生成的 `reconciliation.json` 和 `screenshots/` 留档核对；
  4. 当天验收完即销毁该一次性虚拟机；GitHub 恢复后直接用 `gh workflow run release-e2e.yml --ref main` 切回 GitHub，并在运行记录中核对 `sample-walkthrough` 作业的 `runner_name` 为 `GitHub Actions ...` 且附件 `qingyu-sample-walkthrough` 已上传。

### 3. 公开走查与本地走查的边界

- **搬上 GitHub 的**：公开版本从零安装、青屿虚构样板公司（`examples/qingyu-trading`）完整财务与库存对账、合成样单直投幂等回读、电脑与手机页面截图和零私有词核验（零真实密钥、零真实客户或单据、不连回任何内部主机）。
- **留在本地一次性测试机的**：私有仓库尚未公开的候选分支走查、依赖真实大模型 API 钥匙的交互读单/问答走查、真实渠道联调，以及任何涉及真实企业账本的回放验证。
