# Changelog

## v0.12.1

**装过 v0.12.0 的，请先查红字票**

同一张红字税票再次送来，如果原蓝票号填错，旧版可能把已入账的红票改成“已作废”。销项、进项都受影响。新版先核对同一主体、同一方向的原蓝票。号码缺失、对不上或无法认定唯一有效原单时，系统会先问你，旧票保持原样。升级不会自动改回历史记录。

只查看，不用重送或改票。用有查票权限的账号，分别打开“销项发票”和“进项发票”，清空其他筛选，按红票的开票年份逐年查，包括以前年度。销项在“发票标签”选“红字票”，“票的状态”选“已作废”。进项在“票种”选“红字票”，“票面状态”选“已作废”。筛选项收起时展开更多。

逐张对照红票原件、原蓝票号和实际作废记录。查到的只是待核对的票，确实作废的不用改。原票仍有效的，请交财务核实后处理。

**另外五处修复**

- 同一批货既有少结，又有红字和实物退回，月度对账不再把同一笔退货重复抵扣。
- 去年已经开始收日报，今年第一份还没来，日历也能标出已经过期的缺报工作日。
- 更正加工确认日时，同批同次领料的耗用日期跟着修正，最早到领料时刻。日常巡查不会重改旧账。
- 等待事项到期当天复核，事情还没办好，可以放回去继续等到当天结束。
- 电费读数已记下，哪怕只有一户应付单没开成，同步也会报错。跨年补账单时保留已有的抄表日期。

[安装手册](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.12.1/docs/install.md)的核验链接已随版本走。从 v0.12.0 [升级](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.12.1/docs/operations.md#generic-upgrade)请保留旧目录，在新目录核验后按计划升级。切换时会短暂停写。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/53259219601)，对应本仓提交 `781b7ff931894305e2c2b8dd23d19df8abfa04f5`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `fbf1208005fdcc086654c721f159f9b2d890caa15cf1e4e503766bf31f7208c8`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.12.1 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.12.1 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.12.1 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

## v0.12.0

**自己加一页**

- [发货与未收示例](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.12.0/plugins/bizhub-core/docs/generic-bos-kit/customization.md)多了最近发货日，点日期能找到原单。按客户汇总时也能选最早一次。逐单台账可放文字、日期、勾选和关联单据。
- 栏目类型和币种从原单或报表读取。不同币种分开算，缺币种时列出要补的栏目和单据。旧页面已填的单位可以保留。
- 试装前先在本站只读核对栏目和权限，填错会提示怎么改。试装、切换和退回都有分步提示。窗口拉窄后侧栏收起，台账行首单独排一行。

**跨年查账**

- 跨年后，未结事项仍能查到，期间流水按所选日期显示。交期和原单不在同一年时会显示年份。

**安装与升级**

- [安装](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.12.0/docs/install.md)时，即使镜像各层已经下完，附带内容长时间停住也会换站，仍按同一份固定摘要核验。
- 从 v0.11.0 [升级](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.12.0/docs/operations.md#generic-upgrade)时保留旧目录，在新目录核对校验和，按计划升级。升级期间会短暂停写，请先告知正在录单的同事。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/53238278933)，对应本仓提交 `4fba947c81630b3142a2a4b5810e2263e60d986b`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `ede4a628ce28f06a69c092790f3f85c97d99c7ccde7b966b97a9efc5fcd58a75`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.12.0 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.12.0 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.12.0 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

## v0.11.0

**单据、库存和税票**

- 改错和重投会先核对原单。退货和委外在途按同一套记录计算，提炉时可以一次登记，盘点只记净差。
- 一般纳税人可以在「定制 → 规则」按公司开启分税。收货按净价入库，取得专票后再转税，仍可手工录单。进项、销项科目不齐时，备用科目只认“应交增值税”。没找到会提示先设置。
- 合并重复的往来单位前可以预览影响。报表减少重复读取，再次打开页面会先显示已有内容，随后更新。待审卡把要补的内容和答复放在一起。

**账号和客户自助加页**

- 新建团队成员按岗位包分配角色。升级后，请核对旧账号权限和自定义岗位包，按原有税务规则试一张单。没有开启分税的公司保持原设置。
- [客户给自己加一页](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.11.0/plugins/bizhub-core/docs/generic-bos-kit/customization.md)提供“发货与未收”示例。可以先在副本试装，再切换到原站。菜单和原单沿用登录人的权限。

**安装与升级**

- [安装说明](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.11.0/docs/install.md)分开列出安装包标签和镜像底座号，补充从零开账、首单录入和样板下载说明。安装时使用本版标签，底座号只作核对。
- 从 v0.10.5 [升级](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.11.0/docs/operations.md#generic-upgrade)时，保留旧目录，在新目录核对校验和，按计划升级。需要短暂停写，请先告知正在录单的同事。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/53213274607)，对应本仓提交 `0df2c46f5fbfafa3bbae64206673622e63b67146`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `aeb78054ad65fced49eb32a792ebfb6a879dd894d7bbcd3838b8657b013d81ff`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.11.0 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.11.0 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.11.0 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

## v0.10.5

**收款、付款和改单**

- 有几个银行账户时，先按凭据核对收付款账户。分不清就停下来问。销售现结和随货收款也按同一套办法选账户。
- 订单定金按来源订单抵扣。关单释放剩余定金时，已经抵过发票的部分保留。撤销一张发票的核销，其他订单和发票上的金额不变。
- 一笔钱付几张票时按实际金额分配，钱不够就停在付到的那一张。重送同一笔款只补没挂上的部分。不同付款主体的欠款分开核对。
- 页面更正和消息撤回先核对原单，改错重开时不把已经收付的金额算两次。
- 付上年欠款时可以补记上年欠账，不把这笔支出算成今年的新采购。

**待办和库存**

- 同一件事换了提醒类别，原答复、跟进人和约定日期都还在。到期需要再核对时，能看到上次说了什么。
- 登记耗材、手机扫码移库时，断线后先核对原单。原页还留着单号，过了零点也能查。已提交的不用重交，草稿可以接着办。
- 录入、开箱和财务页面换用统一的按钮、下拉框和输入框。抽屉里下拉框开着时，按 Esc 先收起下拉框。

**新装和首单**

- 安装和升级共用一段下载命令，断线后自动重试、换站，核对官方提交和文件校验和后再使用。
- 样板安装时，验签工具的状态文件存进隔离目录。检查失败会显示子进程报错。

- 从 WorkBuddy 的免费试用转到自己公司用，切回通用版，新建任务，按[安装引导](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.5/docs/install.md#workbuddy-start)连接自己的空服务器。试用数据不会带过去。
- 新公司按自己的时区建会计年度，元旦早上装好就有当年的年度。已建的年度不变。
- 按[安装说明](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.5/docs/install.md)录第一张进货单，先确认应付草稿，再按实际到货入库。整箱买、拆包卖的，建货品时先填一箱几包。

**升级上来的请留意**

- 按[升级与回退](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.5/docs/operations.md#generic-upgrade)在新目录升级，保留旧目录。升级不会替你重记历史单据。
- 收付款用现金或电子钱包时，先检查账本的“付款方式”有没有为本公司设置默认科目。没配好会提示补齐。
- 本版仍按含税金额记账，专用发票的进项税不单独分出。其他限制见[上一版说明](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.5/CHANGELOG.md#v0103)。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/53153154501)，对应本仓提交 `9477a32c8b6fef9fbe9b36862b4a9010cdcacdb0`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `2f0233085e287dfd0d7253e15b8362176f06452ba8f72747999c91827dd36972`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.10.5 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.5 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.5 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

## v0.10.4（未发布）

样板安装检查未通过。保留标签供核对，请使用 v0.10.5。

## v0.10.3

这一版补的是：不是管理员的老板也能把单子办完，投了单当场看得到走到哪一步，先收货后来票、价钱不一样也记得进，银行流水表能直接导，页面上点了没用的按钮和看不懂的英文清掉一批。v0.9.3 到 v0.10.2 都能直接升，账不动。

**升级上来的请留意**

- 升级照运维手册[“照着做”](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.3/docs/operations.md#generic-upgrade)那四步，命令能照抄，停站一到两分钟。
- 还在 v0.10.1 或更早版本的，升完看下面各版的“升级上来的请留意”，那几件照样要做。
- **先按估价收货、发票来了价钱不一样的，请自己打开一个开关**：到“定制 → 规则”，打开“收货成本跟着采购发票走”。打开以后，差的钱由账本自己算进货的成本，每小时算一次，不是当场变；没打开的，采购发票记不进，会用中文写明第几行、差多少、到哪里放行。这一版起新装的默认就是打开的，已经装好的不替您改。
- **头一次导银行流水以前，请管理员先把开户行建好**：到账本的“银行”里，按全名新建一条，比如“中国工商银行”。已经建过银行账户的不用管。新装的自带两百多家常见银行，升级的不替您加。
- 老板岗位升级时会补上三样：看得到、改得了待办和收件，看得到留言。只补给老板岗位，别的岗位不动。
- 改自己的密码要先输原密码。
- Kimi 的默认型号换成 K3.2 Flash。在连接器里自己选过型号的，不变。
- 值班台每轮歇 15 秒，以前歇 120 秒。没有活的时候不调模型、不多花钱。

**投了单，看得到走到哪一步**

- 投完的回执自己跟着变：在读、读完了正在核对、记好了、要您回答；有话要问的，点一下就到那张卡。以前一直写“等待读单”。
- 自己投的单，自己看得到详情，不再说成“别人交的”。
- 不是系统管理员的老板，能看到系统问的话、点确认、把单子收尾。以前账记上了，单子却收不掉。
- 点“按建议记”没办成，写清是哪个按钮、缺什么、接着怎么办。
- 收回来自己办的待办，摆在“要你处理”里，不再停在记账员那一栏没人管。

**头一次用，不再卡住**

- 选货、选客户、选供应商、选仓库时搜不到，就地能新建，手机上也行。以前点了会弹回首页。
- 手机“记一笔”交得出去；换客户不再冒“联系人不属于”。
- “定制”里的规则、加助手、改过什么，按这个账号真能办的事给按钮。钥匙、建账号、装东西仍旧只有系统管理员能办。
- 手填的费用报销，老板和财务能确认了，以前一律被拒。
- 全站清了一批点了没反应、点去别处、重复的按钮；单据卡、确认卡、公司动态上的英文和内部编号换成人话。

**银行流水表直接导**

- “开箱与财务 → 资金”里导银行流水，照余额一行一行核：上一行余额加减这一行，得等于这一行余额。有一行接不上，整份不收，一笔不记，写明是第几行、怎么改。
- 同一份再导一遍、日期重叠着导，只补缺的，不会记两遍。一批代发共用一个流水号、金额一样的，也不会漏。
- 表上写着本方账号、和选的账户对不上的，不收。
- 表里要有“余额”一栏。没有的，在网银电脑版换“账户明细”或“对账单”再导；老格式 `.xls` 先另存成 `.xlsx`。
- 那段日期里账上已经有手工记的流水的，整份停下，写明从哪天起重新导。

**采购和收付款**

- 同一批货不会入两次库：收货单还没开完票，采购单又勾了“更新库存”的，停下来。
- 记采购单时，先付给这家的预付自己抵上；写明先留着的定金不拿去抵。
- 真多付了才问一句；以前没挂满的付款都会提醒。
- 退货、补货挂回同一张客户订单。
- 发票登记了以后，群消息那页写得出是哪一张，点得开。
- 改过的对账单一律重新核，上一版的问话和答复不带过来。

**不重复记**

- 人手工补过的单，写明是照哪条消息补的；那条消息再重读，逐行一样的不再记一遍，单位、数量、金额有一样不同就停下来问。
- 一条消息里两行一模一样的，各对各的单。
- 补记往日的单，日期不再被改成今天。

**快一点、稳一点**

- 十几行的长单子，读完以后的自查和收尾快了。
- 连账本断了一下，自己换一条连接接着办，不再干等。
- 公司动态里，同一件事的几张单合成一条，点开看每一张；重新对账、改挂的，写清挂到哪几张、钱变没变。

**已知限制**

- 页面上只建得了头一个银行账户。公司还有第二个的，请管理员先加一个科目：浏览器地址栏输 `<你打开网页的地址>/desk/account/view/tree`，点开“银行账户”，点“添加子项”，起个名字（比如“建行一般户”），科目类型选“银行”，保存。然后跟总管说“新建银行账户：户名、开户行、账号，记到建行一般户这个科目”，点它出的确认卡。
- 电脑上“销售 → 记销售单”还不能直接选货。请先到“录入”接客户订单、发货出库，再回来记；或者跟总管说一句，比如“给某某开一张今天的销售单，桂花乌龙 10 袋，单价 28 元”，点确认就行。手机“记一笔”手工开的单只存草稿，请到电脑“录入 → 草稿与待入账”里入账，或者在手机上跟总管说。
- “定制 → 助手 → 设备间”，不是系统管理员的老板打开会写着“报错没读到”。不影响记账；要看系统报错，请管理员打开。
- 电脑上的总管没有示例问法，直接打字问就行，比如“谁还欠我们钱”。银行账户弹窗里的“Bank Account No”就是银行账号。数电票页有一列账本内部单号，不用管。
- 建银行账户时，开户行搜不到的（小地方的农商行、村镇银行、外资行），请管理员先到账本的“银行”里加上，再回来选。
- 导银行流水时，日期没选全、最前或最后少了几行的，程序核不出来，导之前请看一眼起止日期。
- 外币户的表，币种写成“美元”“港币”的不收，请改成 `USD`、`HKD` 再传。
- 银行流水不会自动记，请到“开箱与财务”导。报销批准时没付、过后再付的，也到那里办。外发加工、退给供应商的货会停下来，告诉你去哪办。
- 仓管账号看得到订单和收货单上的单价、金额，这一版还藏不住：在账本里锁了，网页收货会跟着坏。看不到的是毛利。
- 拍照录老底子，只拿我们自己做的手写清单试过，没拿真人手写的纸试过；录之前请逐行看一眼。
- 员工垫的车费、饭钱，没有店家单子的，群里说一句还接不住，请到“开箱与财务”交报销。
- 合同写死金额的，后来加减项改了总价，订单上的收款计划不会自己跟着变，请改一下。
- 开账以前卖出去的货退回来，系统里没有原单可退，会写明怎么记，要人手办。
- 一张单有两页、正好分在前后两批里的，不会自己并成一张；停在待核对，写明缺哪一页，请人补上再入账。
- 一条消息里超过 10 张的（比如一封邮件带十几个附件）收不下，会提醒拆开发。
- 163、126 邮箱是新接的，还没拿真的网易邮箱收过信。
- 扫码质检还只有管理员账号能用；员工能扫货看库存、扫工序卡报工。工单里有成本，员工扫不了工单，请把工序卡打给他们扫。
- 这本账按含税金额记，专用发票上的进项税不单独分出来。
- 财务账号看不到连接器：只接了看不了图的大模型时，财务在消息页还会看到“轮到这一张了”，请管理员到连接器页看。
- 送货单写的数量少于实际，或者照片糊、手写数字看错（比如 1 看成 7），系统不一定都能看出来。月底照对账单核一遍。
- 本版不分发桌面或手机安装包。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/52442362678)，对应本仓提交 `9794a8dd6e9b8dba593a854b623b7ed397f1407a`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `bc5fad382dc774cd08b21e9465d6404599e24fe0cf20988f6fe6ec3483a462e3`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.10.3 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.3 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.3 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

**Highlights (English)**

`v0.10.3` lets an owner who is not a system administrator finish the whole loop: see what the reader asks, answer it and close the document. Upload receipts now follow the document from reading to booked. Goods received at an estimated price can be invoiced at a different price: new sites have "receipt cost follows the purchase invoice" on by default, existing sites turn it on under Customize → Rules. Bank statement files can be imported directly and are checked line by line against the running balance; a file that does not add up is refused as a whole, and overlapping or repeated imports never book twice. Missing items, customers and suppliers can be created in place on desktop and phone. The same delivery is no longer stocked twice, supplier prepayments are applied to new purchase invoices, and documents booked by hand are recognised when the original message is read again. Many dead or duplicate buttons, stray English and internal codes are gone. Sites on `v0.9.3` to `v0.10.2` can update directly; amounts and balances are unchanged.

## v0.10.2

这一版补的是：头一天的事跟助手说一句就能办，水电、安装、维修这类做工的行当用得起来，收付款少记错，确认卡一眼看得懂，搬新机器走得通，群里撤回的消息有人管。v0.9.3 到 v0.10.1 都能直接升，账不动。

**升级上来的请留意**

- 升级照运维手册[“照着做”](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.2/docs/operations.md#generic-upgrade)那四步，命令能照抄，停站一到两分钟。
- 还在 v0.9.5 或更早版本的，请升级；升完看下面 v0.10.0 那一节的“升级上来的请留意”，那几件照样要做。
- 业务程序多装了看 Word、幻灯、扫描件的组件，这次要多下载约 240 MB。
- 单子上的单位和货品自己的单位不一样、又没登记过怎么折算的，比如“箱”和“个”，现在会停下来问；以前不出声地按一比一记。在那件货品的单位表里登记一次“1 箱等于 20 个”，以后就不问了。斤、千克、米这类固定的换算不用登记。已经记过的单不动。
- 房租、水电、快递、维修这类没有发票的付款，现在付的时候就记成费用；以前先挂成预付，“这个月赚了多少”会偏多。以前挂着的不替您改。每个月有账单来的，照旧等账单。
- 飞书是您自己建的应用的，要收得到“撤回”，到飞书开放平台给那个应用多勾一个“撤回消息”事件、再发布一次，步骤在“定制 → 连接器 → 飞书”。不勾，别的照常收。
- 挂着的退货待办，升级时会核一遍，货和钱都办完了的自己关掉。
- 单位换成中文名：账本自带的 Box、Set、Kg、Gram、Tonne、Litre、Square Meter、Cubic Meter，升级时改成“箱、套、公斤、克、吨、升、平方米、立方米”，旧单上的单位名跟着改，数量和金额不变；没有的“袋、桶、件、包”这些补上。中文、英文两个都有单在用的，两个都留着，升级结果里会写一句。
- 收付款没有流水号的，以前系统会往“流水号”那一栏塞一串内部编号，升级时清成空的。真流水号、金额、欠款都不动。
- 以前丢弃过的草稿，旧版只贴了个“已弃用”的标签，单子其实还是草稿，升级后会重新列出来，再丢弃一次就行。新版丢弃的，单子留着、写成已作废，不再出现在草稿里。

**头一天的事，跟助手说一句**

- 说“给小王开个账号，管仓库”，助手弹一张卡，岗位写的是人话，点一下建好。头一次的密码只在卡上显示一次。
- 老底子也能这样录：现有的库存、别人欠您的、您欠别人的、客户名单。发一张表格、拍一张照片，或者直接报给它听都行。先给您看每一行和合计，点了才录。照片上没看清的格留空，当场补，不猜；和表上的合计对不上，写明差多少、差在哪一行。一份最多 500 行；录过的再发一次会跳过，不会翻倍。
- 想把公司名、电话印在送货单最上面，说一句就行。没加过的，送货单和以前一样。
- 单子记错了，说“把这张作废”，卡上先写清作废哪几张、库存和欠款各退回多少，点了才办。收过款的，钱还留在账上。
- 助手的对话框能带表格和照片了。这几样在手机上也能办。
- 让助手“记一张发货，再把发票开了”，两张单自己挂好，首页不再说“货已发，还没开销售单”。收货和应付也一样。

**做工的行当**

- 单子上哪一行是货，哪一行是人工、安装、运费，读单员分得清了。人工这类不当库存货，不再报“库存不够”。以前建错的，卡上点一下就能改过来。
- 干完活、写了完工或验收的单子，记成卖出和应收；光有客户签字、还没干的，记成订单。看不出干完没有的，问一句；客户、项目账上还没有的，同一句里一起问。
- 干完当场收的钱，和这张单一起记。单子上写着“已收定金”“已付定金”的：先对账上这家以前的收付款，对得上就是那一笔，不多记一遍；分不清是哪一笔的，摆出来问您；以前一笔都没有的，照记一笔。
- 外包师傅的工钱条，记成欠师傅的钱，付了自动抵掉。
- 收到合同，会告诉您是哪家、做什么、多少钱、分几次付，问要不要建成订单；您点了才建。以前回一句“合同不在这里记账”就关了。建成以后，哪天该收多少、质保金多少，写在订单自带的收款计划里；合同上没写日期的那几次，日期是照工期估的，会写明。
- 员工先垫钱买的料，在群里说一句是谁垫的就行：店家那张照记，再派一条报销给您，您点“批准”，就从欠店家变成欠他。
- 人工、运费按“次”写的单子，照“次”记，不再停。

**收付款**

- 没写怎么付的，停下来问一句“用什么付的”，不留空。只有单子上写“已收定金”“已付定金”那种不另问，付款方式先空着，备注写明没核实。
- 单子和收款一起发来、写明付的就是这张的，直接挂这张，不再挂到年初的旧单上；现结的客户也不会多记一笔现金。一条消息上有几票货、分不出付的是哪票的，停下来问。
- 收款、付款说了是哪张单的，就挂哪张；没说的，照旧先还最早的。单子缺了价、您在卡上补完才记上的，早先付的那笔也会自己挂过来。
- 有几个银行户的，按单子上写的本方账号记到各自的户头，不再都记进默认那个。
- 收到、开出承兑汇票，能直接记了；没有“应收票据”科目的，升级时会补一个。
- 勾了“现结”的客户，没写方式的按现金记；发货前账上不是两清的，只挂上已经收的，差多少留作应收。
- 先收的定金、先付的预付，单子后到的，把那张收付款再送一次就挂上；以前只有付款能这样。
- 先记成预收预付、后来挂上单子的，现在改得了日期和参考号；以前弹“科目不一致”，改不了。
- 没有流水号就空着，不再塞一串内部编号。
- 作废一笔付款，卡上写明它付的是哪张应付、那张还留着变回没付，由您决定要不要一起作废。

**一件事几个来源，账上只记一份**

- 发票先到、付款回单后到，或者反过来，谁先到谁先记，后到的只挂上去、补原件，费用不会算两遍。
- 先导了银行流水、后来又送来回单的，同一家、同一天、同样多，停下来写明像哪一笔，您说是另一笔才另记。
- 来了一家新公司，名字和账上已有的只差一两个字的，不会当成那家记：值班台停下来核原件，原件上印着新公司全称的，照着建一家再记；认不准的问您。
- 税票的开票日照票面记。退过货的单，后来的票只挂得上没退的那部分。

**确认卡看得懂**

- 助手和记账员让您点的卡，先只写四样：给谁、什么货、多少钱，库存和欠款各变多少，比如“蓝格子布 3 米 × 15 = 45 元”“少 3 米”“多欠 45 元”。其余收进“看明细”。
- 改旧单的卡，写明改的是哪天、谁家的哪张，现在是多少、改成多少，不再露内部编号。
- 真有别的单跟着变，才出黄底提醒、才要您勾一下。

**您定过的数**

- 您改定的数量、价钱，记账员不会再照着原件改回去。它看着有疑点，会把两边的数都写上来问您。
- 改了单价，货单和应收应付一起跟着改。以前只能改应收，往高改还会被账本拦住。
- 哪一栏是谁、什么时候、从几改成几，账本自带的修改记录里都有，照您的话改的会写明是您说的。
- 单子还停着没记，群里又来一句“人工应该 350，不是 300”，会写清两个数来问您；以前当成补充收掉，照 300 记。
- 您交办给记账员的事，没办完之前不再先算成异常。
- 收到一张票、账上还没有应付可挂的，值班台补记了应付，能接着把票挂上去；账上没有的供应商，原件上印着全称的能照着建，同名、同税号的不会建出第二家。以前这两处都会卡住，要您自己来办。
- 值班台照您的话改单，不再因为程序觉得“这张单和这件事没关系”被挡住、回头又来问您。
- 把一条待办收回来自己办、或者改派给别人，在哪儿改都算数，包括账本后台。

**看不到成本的岗位**

- 销售录单这类看不到成本的账号，打开、保存单子时，不会再从修改记录里带出成本和毛利。

**公司动态**

- 只要账上有的单，动态里就有：客户下单、日记账、作废的收款、助手或账本后台建的出入库单，以前会漏。
- 客户收款一笔一行，写明是哪家；以前并成“几家回款共几笔”。

**撤回的消息**

- 群里的消息撤回了，以前已经记的单没人管。现在记成收款的当场作废，原单留着；记成付款、送货、收货这些的，“要你处理”里会有一张，写清是哪几张单，要不要作废由您点。
- 网页上投错的，点一下撤回：还没读的不再读；正在读的，读完也不记；已经记了的，一分钟内照上面这样办。
- 微信群、飞书、网页投的都管。企业微信机器人和钉钉不把同事的撤回告诉系统，发错了请在那张单上点“更正或作废”。

**收件和读单**

- 几个人的单子一起来，不再一张等一张。样板机上十个人各发一张，全读完从 5 分多钟降到不到 3 分钟。
- 一次发二十来张也读得完：满 10 张自己另起一批，不用拆开重发。网页一次能交的从 12 MB 放宽到 40 MB，十张手机原图一次交得完。
- 单独发给飞书、钉钉机器人的那句话也收了，和前面的图算一件。以前只收图。
- 邮箱收进来没读成的单子，待办里列得出来，能重读、能点“不用记”。附件坏了收不下的，也给您列一条。以前都是悄悄没了。
- 微信群、邮箱里收不下的（太大、太多、取不到），“要你处理”里会写明是谁发的哪份、为什么、怎么办。
- 加了密、但不用密码就能打开的 PDF 照常读；真要密码的，写清楚是密码的事。
- 从税务局下载的 PDF 发票，放进“开箱与财务 → 数电票”能直接认、直接登记了，以前一份都认不出，要您去补 XML。水电票里税额那格空着的、铁路客票、名称折成两行的还认不了，会停下来请您补。一个文件里合了几张票的，请一张一个文件传。
- Word、WPS、幻灯，还有复印机扫的没有文字的文件，现在能收、能看。
- 一件事分几条发的，读单员能往前翻同一个群 36 小时里的图，也知道前面那条记到哪了，少问、少记重。

**送货和退货**

- 订单上有白送的那一行，照订单能发货了。
- 新装的账本，单位都是中文名，“箱、件、包、桶、袋、公斤、千克、吨、米、方”这些一开始就有。以前按“箱”建货品会报错。真没有的单位，会写明怎么建，不再只报“找不到”。
- 常用单位自己折算，不用登记，也不问：斤、两、千克、公斤、克、毫克、吨，米、厘米、毫米、公里，升、毫升。按千克管的货，单子写“3 斤”就记 1.5 千克；200 千克也不会再记成 200 吨。
- 记进货单时说了要进仓、货品却没设成库存货品的，当场说明“库存数不会变”。以前账记上了，货没进库存，也不说。
- 后到的快递单号会补到原来那张发货单上；一票两个号写全，几张单共用一个号也认得。
- 退货的货和钱都办完，待办自己关；您在账本页面里自己办的也算。同一件退货又来一封信，接着原来那件办，不再重问。

**搬新机器、停电**

- 旧机器坏了多久都能搬：只要有异地备份，放了几天都能恢复到新机器接着用，屏幕写明账恢复到几点几分，那以后的单要补录。以前备份超过三天，新机器就开不了门。
- 恢复完，屏幕直接给出下一步要运行的整行命令。异地备份连不上，会写真正的原因：钥匙不对、密码不对，还是目录不对。
- 运维手册把搬机器收成一段七步，[照着做](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.2/docs/operations.md#keys-after-restore)就行。网页上填的钥匙跟着账本过去，不用重填。
- 停电不用管：来电开机后，网页、账本、收件自己起来。我们在正开着单的时候直接断过电，已经存进去的单一张没丢，账是平的。
- 页面顶上那条备份提醒照实说了：没配异地备份的，写明本机备份正常、只是还没配异地备份，和怎么配；以前一律说“备份没有按时成功”。真没备成的照旧报。

**自己搭定制，少走弯路**

- 定制手册多了一节[“前人踩过的坑”](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.2/plugins/bizhub-core/docs/generic-bos-kit/customization.md#前人踩过的坑)：十二条真出过的事，每条写清为什么、该怎么做、搭完怎么验、程序能不能自动挡住。帮您搭的 AI 动手前会先读，做完逐条自查，把结果告诉您。
- “定制 → 让我的 AI 来改”那条路放宽了：按箱进按包卖、满多少打折、哪个岗位看不到哪一栏，这些账本自带能设的，AI 先跟您说清、您点头就能改。以前手册叫它一律说做不到。

**已知限制**

- 仓管账号看得到订单和收货单上的单价、金额，这一版还藏不住：在账本里锁了，网页收货会跟着坏。看不到的是毛利。
- 拍照录老底子，只拿我们自己做的手写清单试过，没拿真人手写的纸试过；录之前请逐行看一眼。
- 员工垫的车费、饭钱，没有店家单子的，群里说一句还接不住，请到“开箱与财务”交报销。
- 合同写死金额的，后来加减项改了总价，订单上的收款计划不会自己跟着变，请改一下。
- 开账以前卖出去的货退回来，系统里没有原单可退，会写明怎么记，要人手办。
- 一张单有两页、正好分在前后两批里的，不会自己并成一张；停在待核对，写明缺哪一页，请人补上再入账。
- 一条消息里超过 10 张的（比如一封邮件带十几个附件）收不下，会提醒拆开发。
- 163、126 邮箱是新接的，还没拿真的网易邮箱收过信。
- 扫码质检还只有管理员账号能用；员工能扫货看库存、扫工序卡报工。工单里有成本，员工扫不了工单，请把工序卡打给他们扫。
- 这本账按含税金额记，专用发票上的进项税不单独分出来。
- 银行流水不会自动记，请到“开箱与财务”办。报销批准时没付、过后再付的，也到那里办。外发加工、退给供应商的货会停下来，告诉你去哪办。
- 财务账号看不到连接器：只接了看不了图的大模型时，财务在消息页还会看到“轮到这一张了”，请管理员到连接器页看。
- 送货单写的数量少于实际，或者照片糊、手写数字看错（比如 1 看成 7），系统不一定都能看出来。月底照对账单核一遍。
- 本版不分发桌面或手机安装包。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/52128865613)，对应本仓提交 `1eddf6c108c857a9d57ceb10cfcb82e318ecea3c`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `781c2936ae7aac2cfa839b33a5c53603826b78740de87da00a9730d6b3e525ab`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.10.2 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.2 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.2 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

**Highlights (English)**

`v0.10.2` lets a new owner do the first-day work by asking the assistant: create staff accounts, load opening stock and balances from a sheet or a photo, set the letterhead, cancel a wrong document. Trades that sell labour can use it: labour lines are no longer treated as stock, finished work and cash taken on site are booked together, and contracts can become orders with a payment schedule once the owner agrees. Confirmation cards now lead with who, what, how much and what changes. Units ship with Chinese names and common weights and lengths convert on their own; an unregistered conversion stops and asks instead of assuming one to one. Payments ask for a missing method, follow the invoice the customer names, use the right bank account, and accept bank drafts. Messages recalled after booking are followed up. Moving to a new server works end to end even when the last recovery point is days old. Sites on `v0.9.3` to `v0.10.1` can update directly; amounts and balances are unchanged, and standard English unit names are renamed to Chinese.

## v0.10.1

这一版补的是新客户自己过不去的几处，和读单时重复问、问错的几处。从 v0.10.0、v0.9.5 都能直接升，升完不用改设置，账不动。

**升级上来的请留意**

- 升级照运维手册[“照着做”](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.1/docs/operations.md#generic-upgrade)那四步，命令能照抄。
- 从 v0.9.5 或更早的版本直接升上来的，先看下面 v0.10.0 那一节的“升级上来的请留意”，那几件照样要做。
- 工作台和手机上的“值班台”改叫“记账员”，和助手页一个叫法，人和事都没变。跟总管说“值班台”它也懂；您写过“只给值班台”的规矩照样管用。

**刚装好，看得懂下一步**

- 收了货还没记应付的，以前首页一个字不提，“还欠供方”甚至写“确实为零”。现在写“另有多少钱货已收，还没记应付”，点开列出是哪几张收货单、怎么补。“客户还欠”“本月净销售”也一样，发了货没开销售单的会写出来。
- 真的没有的，写“没有欠款”“本月还没有销售”，不再写“确实为零”。
- 还没接大模型就投单，以前一直写“轮到这一张了”。现在写“单子收好了，接上能看图的大模型才会读”，旁边能点过去接。
- 还没开公司就用手机打开，会写明请用电脑打开哪个网址、点哪里。
- 选货品、客户、供应商的分组，录入页里显示中文名；账本后台里还是英文。
- “定制 → 让您自己的 AI 来改”，接 WorkBuddy 改成贴一行就连上：那一行页面上能直接复制，网址是您自己的，后面点哪几下也写清了。以前照着做，它的窗口里会一直显示没有连接。

**没有域名先装，以后能换**

- 装的时候没填域名的，办好域名以后能直接换成有域名，不用重装，停站不到一分钟；账、附件、账号、密码都不变，各人重新登录一次。以前装好就换不了。步骤见运维手册[“换成有域名”](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.1/docs/operations.md#add-domain)。
- 要换另一个域名，或者换回没有域名，也是同样几步。
- 换过网址的，以后搬到新机器恢复备份，新机器要照第一次装的时候那样填；填得不对，报错里会写该怎么填。

**国内下载卡住，自己换站**

- 装的时候，国内下载站连着 2 分钟没动静，或者下到一半断了，安装程序自己换一个站接着下，下好的不重下，密码不用再输。以前会一直等，看着像死机。都不行才停下来，写清试过哪几个站、怎么再来一次。公司自己写的镜像站设置，一律不动。

**读单记账**

- 规矩可以只管某一个群了。您写“某某群发来的单子，按这样记”，读单员看得到单子来自哪个群，群名照“定制 → 连接器”页上显示的写。飞书、钉钉、企业微信都行。以前写了群名，它不会照做，也不说。
- 每个群各排各的队。以前全公司的单子排一条队，一张卡住，别的群也跟着等；现在最多三个群同时读，一个群卡住不耽误别的群。记账还是一张一张记，不会撞。
- 同一张图、同一条消息再读一遍，不会记第二遍，也不会把旁边那一笔改掉；一条消息里有两笔收款的，两笔都记。
- 您答过“是另一笔”的，不再问第二遍。
- 单子已经写进账本的，不再报“没读成”又办一遍。
- 数量比原单还能收、能发、能开票的多，停下来写明多了多少、像是已经记过，等人核对；以前写成没读成，一遍遍重读。
- 跟总管说“把某张单的数量改成多少”，出确认卡更稳了；以前同一句话，有时出卡，有时说改不了。

**已知限制**

- 163、126 邮箱是新接的，还没拿真的网易邮箱收过信。
- 扫码质检还只有管理员账号能用；员工能扫货看库存、扫工序卡报工。工单里有成本，员工扫不了工单，请把工序卡打给他们扫。
- 这本账按含税金额记，专用发票上的进项税不单独分出来。
- 银行流水不会自动记，请到“开箱与财务”办。报销批准时没付、过后再付的，也到那里办。外发加工、退给供应商的货会停下来，告诉你去哪办。
- 财务账号看不到连接器：只接了看不了图的大模型时，财务在消息页还会看到“轮到这一张了”，请管理员到连接器页看。
- 送货单写的数量少于实际，或者照片糊、手写数字看错（比如 1 看成 7），系统不一定都能看出来。月底照对账单核一遍。
- 本版不分发桌面或手机安装包。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/51928494521)，对应本仓提交 `68dd8024883c7a8dd2d649b8b5b8bad0187b40f8`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `481386eabaa29b6145b2b074d0f55fcac8bf084f32f9845f8b5a1967bd794369`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.10.1 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.1 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.1 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

**Highlights (English)**

`v0.10.1` clears spots where a new customer gets stuck without help. The home page now says when goods were received but not yet billed (or shipped but not invoiced) instead of a bare zero. Uploads say plainly when no vision model is connected yet. Reading rules can target one chat group by its real name in Feishu, DingTalk and WeCom. A stalled download mirror is swapped automatically. A site installed without a domain can move to one later without reinstalling. Reading the same message again never books it twice, and an answer you already gave is not asked for again. The "duty desk" label is now "bookkeeper" on the work pages. Sites on `v0.9.3` to `v0.10.0` can update directly; the ledger is unchanged.

## v0.10.0

从这一版起，照片和文件发进来，系统能自己读、自己记账。钥匙、收件、调左边菜单、暂停值班台都在网页上办，不用改服务器上的文件。

**请尽快升级**

- 以前几版（含 v0.9.5），看不到成本栏的员工，懂技术的能从别的口子问到成本价。这一版堵上了，升完马上生效。
- 修了一处会让测试数据写进账本的口子，请升级。
- 以前几版（含 v0.9.5），只要有人开着网页没关，备份就会失败，还把整站停在那里、自己起不来；每晚自动备份也一样。这一版修好，开着网页照样备份。

**升级上来的请留意**

- 升级照运维手册[“照着做”](https://github.com/kingcharleslzy-ai/bizhub-bos/blob/v0.10.0/docs/operations.md#generic-upgrade)那四步，命令能照抄，装的时候填过什么不用记。
- 已经因为开着网页备份停在那里、网页打不开的，不用先救，直接照升级步骤做就能升上来，账不变。照 v0.9.5 发布页加过那条备份设置的，留着不碍事。
- 付款方式的英文名会改成中文（Cash 改成“现金”，Wire Transfer 改成“转账”等），以前的付款单上也跟着变，金额不动。
- “设置 → 成员和权限”会再出现一次“准备录单岗位”，点一下，库存行的成本栏才收好，员工才能扫码报工。没点之前，已有的员工照常用，新开员工账号要先点它。
- 已经开着自动读单的，升级以后认得清的单会直接记，出计划时打印的清单里写着这一行。想先看一眼再记，到“定制 → 规则”最后一步“记账，还是问您”，逐种改成“每张都先给我看”。
- 以前没开自动读单和值班台的，升级不会替你开。要用就照安装说明“后台工人”那一节，多加一行再出一次计划。
- 升级前就退过货、还没办完的订单，再发货时看一眼应收开了没有，没开就在网页上补一张。
- 以前在网页上建的员工账号登不进来的，到“设置 → 成员和权限”点那个人的“管理 → 重新启用”。这一版起，新建的直接能登录。
- 打印的默认版式不替你改。想默认用中文版式：“设置 → 备份和版本 → 账本后台”，打开“单据打印格式设计器”，分别打开“中文送货单”“中文采购单”“中文销售单”，点“设为默认”。不想印英文大写金额：在账本后台搜“Global Defaults”，勾上“不显示大写金额”，保存。

**自动读单能用了**

- 以前几版开了自动读单也读不出来，这一版修好。升级以后，以前留着没读的消息会接着读。
- 认得十种：客户付款、付给供应商的款、供应商送货单、发货单、客户退货、销售折让、客户订单、采购单、发票、对账单。没有订单也能记发货和到货，应收应付一起记。
- 认得清的直接记进账本，原图和原话挂在单上。照片看不清、没写价、客户认不出、超过订单、库存不够、像是记过的，停在“要你处理”里等人点，写明缺什么。
- 单号不同的两张单，就算同一天、同一家、同金额，也各记各的；没写单号的才停下来问是不是同一张。一次投好几张也一样。
- 只有图、没有字的 PDF（扫描件）能收能读了，网页投的、邮件附件里的都行。
- 开了值班台的：停下来的单它先查一遍，能定的记上，定不了的才问你。你答一句，或者自己点，都行。新客户、新供应商、新货品也一样：它问是不是新的，你答“是”，它就建好档、把这张单记上。没写单价的、像是记过又没写单号的，它不自己定，一律问你。日期、时间、数、对方有一样对不上，排在最前面的答案就是“是另外一笔”。要到账本后台才能办的（比如外协送回的货），它留给你，自己关不掉。你选了“每张都先给我看”的，它不碰。暂停它、模型断了，单子照样在你这儿，能直接点。
- 员工交上来的报销停在“要你处理”，写明谁、报多少、买什么，照片点得开；你点“批准”就记账，钱已经给了的一起记付款。
- 单上印着仓库名的，照账本里仓库的名字认；对不上的问你是哪个仓。
- 微信、支付宝收付的钱各记各的账户。升级后自动多出“微信”“支付宝”两种付款方式和对应的钱包账户；你自己建过微信钱包账户的，接着用原来那个。有两个以上微信户的，系统不替你选，请自己在“付款方式”里新建“微信”并选好账户。看不出用什么付的，系统会停下来问你，在待办上选一下就记。要加别的方式：先在科目表的银行账户下面加一个账户，再在“付款方式”里新建一条、填上这个账户，读单员就认得。升级以前记进现金或银行存款的微信、支付宝单子不会自动改，需要的话跟总管说改哪几张。
- 只答了客户是谁、没说价的，会再停一次，写明用的是账上的什么价，你点了才记。
- 记错了在网页上改：改价、作废都在那张单的右上角；一次记成的货单和应收应付一起作废，库存和欠款跟着回去。
- 系统记的单，在账本后台点“取消”再点“修订”，也存得进去了；以前几版会被挡住。
- 退货、折让换原单，直接从这一家的单里挑，写着日期和金额。
- 录单选货品，编码和品名写成一样的，下拉照样显示品名；以前几版只显示分组名，几种货看着一模一样。
- 订单退过货再补发，不会再说开票超额。

**总管和助手**

- 问总管“这个月赚了多少”，以前明细一多，毛利会多算一倍，这一版修好，直接用账本自己的合计；问谁欠钱，也会写明是从开票日算还是从到期日算，不再把开票久了说成逾期。
- 跟总管说一句“帮我把收单的邮箱接上”，它弹出一张卡，一步一步带你办完。钥匙只填在卡里的密码框，不进聊天。
- 打开总管，等你回话的事摆在最上面，点一下就算答了；手机上也能答。值班台暂停着，会当场告诉你这件还在你手上。
- “定制 → 助手”只剩两位：总管跟你说话；记账员在后台干活，读单、值班台、复核、归档都在它那一间，每道工序能单独换模型。
- 想用扫码报工、质检，跟总管说一句“打开车间报工”，它弹一张卡，你点一下就开。
- 改了读单的规矩，可以拿几张旧单试一遍，看结果和当时记的差在哪，不动账。要等几分钟，走开十分钟内回来还看得到。

**连接器、定制**

- “定制 → 连接器”每家单独一页，照着步骤填，当场告诉你通没通。能接两家大模型、邮箱、企业微信、飞书、钉钉，以及企业微信官方的会话存档。
- 钥匙加密存在你自己的账本里，页面不再显示，跟着账本一起备份。
- 群消息默认不收，在网页上勾哪几个群就收哪几个。
- 左边菜单能藏、能挪、能加页，全公司一份，每个人还能有自己的一份。
- 值班台遇到故障会隔几分钟自己再试，好了接着办；以前出错三次就停住，要找人重启。
- 值班台能在网页上暂停和恢复；一件事可以交给值班台或财务。
- 员工能用手机扫一扫了：扫货看还有多少，扫工序卡报自己的工，看不到工时费率和成本。报工、质检装好时关着，做加工的厂到“定制 → 插件 → 车间报工、质检”点“打开”。先在账本后台的员工档案里，把他的登录账号填到“用户帐号”那一栏。
- 团队成员可以选“财务”岗位：能记收付款、开单、登记发票，进不了钥匙和系统设置。

**打印和信件**

- 新装的公司，发货单、采购单、销售单、盘点表、对账单，点打印默认就是中文版式；收据、收货单不再印英文的大写金额。
- 报价单、客户订单、采购发票打出来，抬头和标题也是中文了；以前印的是“Sales Order”“Billed To”，序号那栏写成“否”；英文的大写金额也不印了。升级以后老公司也跟着变。
- 账本后台里点打印，预览打得开了；以前几版是一页“找不到”。
- 单子能印成 PDF 了：以前几版漏了一行设置，在账本里点打印、下载 PDF 会报错。
- 收据、收货单这些打给外人的单子，不再印出“来源键”“来源消息”“依据”这类内部栏。以前几版会印，已经发出去的请留意。
- 收据、送货单、收货单上写给自己人看的备注、说明也不印了，屏幕上照样看得到。
- 你付出去的钱，截图上没印付款方的（微信、支付宝多半没有），按本公司付的记，不再停下来问。
- 付款截图上没有流水号的（微信转账多半没有），照记，不用自己编一个；同一张截图再发一次，会停下来问是不是同一笔。
- 收款、付款没填银行流水号的，那一栏印“转账 12-25”，不再印一串内部编码。
- 重设密码信里的链接就是你们平时打开的网址，外人伪造不了；抬头图、报表里的图也能印出来。

**用自己的 AI 查账、改账**

- 自己的 AI 工具可以用本人账号登录，不用保管钥匙：在浏览器里点一次“允许”就行，只能做本人能做的事，随时收回。登录后只准跳回本人电脑。

**开账和日常**

- 新装的公司，默认仓库都是中文名：仓库、在制品仓、成品仓、在途仓。
- 装机和升级会自动备好一个“不良品仓”。送货里有拒收的，合格的进原来的仓，拒收的进不良品仓，应付只记合格的。
- 期初库存提交以后，货品的默认仓库自动填好，收货、发货认同一个仓。
- 新装的公司，手工建货时单位默认是“个”；已经在用的公司，这个设置不动。
- 支付宝商户后台的“资金流水”能导了。
- 外协单收回多少，加工费的应付就记多少；从加工厂直接发给客户的也算，不会多记。
- 新公司默认不对拒收的货开应付；已经在用的公司，这个设置不动。

**企业微信、飞书、钉钉收单**

- 在“定制 → 连接器”里用手机扫一下就能接上，编号和密钥自动存好，不用抄。三家都真扫过、真记过账。
- 修好：钉钉发来的照片一张都收不进来。以前各版都有这个毛病，用钉钉收单的请升级。
- 机器人会回话了：图收到了回“收到了，正在读”，没取下来会请您再发一次。
- 群里 @ 了它的，每条也都回一句；没回话就是没收到。钉钉手机上在群里发照片，先把照片插进输入框，再 @ 它，一起发出去。
- 一条消息里超过 10 张图，整条不收，会马上告诉发的人分几次发；以前不吭声。
- 在没打开的群里 @ 它，它会告诉您怎么打开。
- 单独发给它的单子，停一分钟就开始读，以前要等三分钟。群里不变。
- 三家的连接器页都有“接通以后怎么用”。自己建飞书机器人的，要多开一样权限“以应用身份发消息”，它才能回话；不开也照常收单。

**装机、升级、备份**

- 装到一半断了，再装一次会把缺的补齐。
- 升级前请先把停着的付款、收款卡答完：旧卡上的付款方式是升级前读的，升级后再答，微信、支付宝付的会从银行户出。
- 升级没成会自己退回旧版、照常开着，写明真正的原因；升成以后，数据结构没变的也能退回上一版。
- 管理员能在网页“设置 → 备份和版本”里做一份备份、下载到自己电脑；员工账号和没登录的下不到。
- 账本不会再因为后台报平安一天天变大。以前攒下的不碍事，不用清。
- 恢复备份对不上时，分开写明是版本不同、文件不完整，还是公司名不同。

**已知限制**

- 163、126 邮箱是新接的，还没拿真的网易邮箱收过信。
- 扫码质检还只有管理员账号能用；员工能扫货看库存、扫工序卡报工。工单里有成本，员工扫不了工单，请把工序卡打给他们扫。
- 这本账按含税金额记，专用发票上的进项税不单独分出来。
- 银行流水不会自动记，请到“开箱与财务”办。报销批准时没付、过后再付的，也到那里办。外发加工、退给供应商的货会停下来，告诉你去哪办。
- 已经装好的老账本，几个默认仓库还是英文名（Stores、Finished Goods 等），网页上显示中文；账本不让改仓名，这一版不动它。
- 还没接大模型就投单，页面会一直写“轮到这一张了”，不会读。到“定制 → 连接器”填好钥匙，它自己接着读。
- 装的时候没填域名的，这一版以后不能直接改成有域名；近期就要给手机和同事用的，先办好域名再装。
- 送货单写的数量少于实际，或者照片糊、手写数字看错（比如 1 看成 7），系统不一定都能看出来。月底照对账单核一遍。
- 本版不分发桌面或手机安装包。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/51884957770)，对应本仓提交 `a04ff3ab1fd0ba053aa1340e34884dfbfb61326d`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `4c58d4933cd0d51cdb353a29d00bcf43ee3fa351868dff2c1ede9f3f23ee202b`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.10.0 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.0 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.10.0 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

**Highlights (English)**

From `v0.10.0`, photos and files sent in are read and booked automatically. Clear documents (receipts, payments, deliveries, returns, orders, purchase orders, invoices, statements) go straight into the ledger with the original picture and wording attached; anything unclear waits in "Needs you" with the reason. Model keys, mail, WeCom, Feishu and DingTalk intake, the side menu and pausing the duty desk are all handled on the web page. The supervisor assistant now answers from the ledger's own totals. Printed documents use Chinese layouts and no longer show internal fields. This version also closes a gap that let staff accounts read cost prices through another endpoint, and one that could write test data into the ledger, so please update soon. Amounts are booked tax-inclusive; input VAT is not split out. Sites on `v0.9.3` to `v0.9.5` can update directly.

## v0.9.5

本版只修备份：和总管说过话以后，每晚的本机备份和升级不再失败。系统功能、账本和三件镜像都和 v0.9.3、v0.9.4 一样。

- 以前备份时碰到不认识的工作文件，会整份拒绝。和总管说过一次话就会多出这样一个文件，从当晚起本机备份失败，也升不到新版；账没有动。现在不认识的文件照样存进备份，恢复时一起放回；能自动重做的临时文件和登录凭据不带。
- v0.9.3、v0.9.4 上已经碰到的，照升级说明升到这一版即可，账和设置都在，不用先清什么。升完当晚的备份就会成功，也可以马上运行一次 `sudo ./bizhubctl backup`。
- 开了值班台、它最近一次办事又没办成的机器，升级末尾会提示值班台没通过检查；站这时已经在新版上。以前停在这一步时，每晚备份还指着旧版的程序，现在会先改指到新版；备份时碰到同样情况，也不再把已经做好的那份备份删掉。

安装器沿用 v0.9.3 的[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/50762420182)，对应本仓提交 `aac3b7b39d424a641fb5e062066b56b7af3a6f49`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `8f4a4a0aaea388d45521722e11a12f46f2358f8b114490797b09766b18ac4806`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.9.5 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.5 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.5 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

**已知限制**

- 新站头 72 小时里本机备份失败，页面上不提醒；72 小时以后管理页顶上有红条，值班台多一条“备份提醒”。想随时确认，运行 `sudo ./bizhubctl status`，看 `local_backup` 是不是 `ok`。
- AI 自动读单和 AI 总管对话这一版还用不了，v0.9.3、v0.9.4 也一样，等下一版：自动读单开了也读不出来，消息会留着没读；总管对话填了模型钥匙也答不上。先不用为它们配置。账本、页面录入、对账和报表不受影响。
- 国内镜像站由第三方维护，都不通时会改走官方地址，可能要几个小时。本版不分发桌面或手机安装包。

**Highlights (English)**

Version `v0.9.5` only fixes backups. Talking to the supervisor assistant once used to leave a work file that the backup refused, so nightly local backups and updates failed from then on (the ledger was never touched). Unknown files are now saved and restored with the rest, while rebuildable temporary files and credentials stay out. Sites on `v0.9.3` or `v0.9.4` that already hit this can update directly. The three images are the same as in `v0.9.3`. Automatic AI document reading and the AI supervisor chat are not usable yet in this version or in `v0.9.3`/`v0.9.4`; they are planned for the next release.

## v0.9.4

本版只改下载：国内装得下来。系统功能、账本和三件镜像都和 v0.9.3 一样。

- 安装或升级时，公司时区在国内的，镜像先走国内镜像站，不通自动换下一条，最后才走官方地址。每份镜像照旧按固定摘要核对，内容不对会被拒收。时区不在国内的，照旧走官方地址。
- 机器上已经有自己的镜像站设置的，一律不动。
- 下载时会写正在下哪一份、从哪条路下。没下下来会说清先查什么，原样再运行一次即可，下好的部分不会重下。
- 说明书补了 Ubuntu 自带的 Docker 包、国内下载慢怎么办、源码克隆卡住怎么办。

安装器沿用 v0.9.3 的[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/50762420182)，对应本仓提交 `aac3b7b39d424a641fb5e062066b56b7af3a6f49`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `8f4a4a0aaea388d45521722e11a12f46f2358f8b114490797b09766b18ac4806`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.9.4 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.4 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.4 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

**已知限制**

国内镜像站由第三方维护，都不通时会改走官方地址，可能要几个小时。从旧版 Docker 升到 29 的机器认不了镜像站设置，安装器会提示，办法见安装说明“国内下载慢或下不来”。本版不分发桌面或手机安装包。

**Highlights (English)**

Version `v0.9.4` only changes how images are downloaded. When the company time zone is in mainland China, install and update try domestic registry mirrors first and fall back to the official registries. Every image is still pinned and checked by digest, and existing mirror settings on the host are left alone. The three images are the same as in `v0.9.3`.

## v0.9.3

本版修正采购、资金和客户对账的数字，简化新站建档和日常值班。

- 精简通用底座，值班更正按关联单据核对，去掉重复检查和文字猜测。值班账号可只读查看本人待办关联的单据类型和单号。手机打包工具升级后，原有的 18 条依赖安全告警已清零。
- 录单时，表头指定的仓库会带到未单独指定仓库的货品行。手动选过仓库的行保留原选择。
- 采购按月分组时，订单只展示进度。电脑和手机都把应付单与收货后尚未开应付的部分计入采购额。
- 首页账上资金默认合计银行和现金科目，同一科目只算一次。企业可限定为只看已关联的公司银行账户。
- 客户对账只在企业明确启用现结免票时抵减相应的未开票金额。退库与红字单无法唯一配对时，显示待核提示。
- 建档时可从空列表新建资料，报销页可新增并刷新职工，导入流水时可建银行账户、查资金来源。未装人事模块或未配置模型时给出操作提示，手机列出待完成的开箱步骤。仓库、单位、付款方式、科目和表单字段优先显示中文。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/50762420182)，对应本仓提交 `aac3b7b39d424a641fb5e062066b56b7af3a6f49`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `8f4a4a0aaea388d45521722e11a12f46f2358f8b114490797b09766b18ac4806`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.9.3 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.3 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.3 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

**已知限制**

采购台账打开后，若有人补开了应付单，请刷新整个台账再查看来源。只刷新来源抽屉可能重复计算已开应付的收货金额。本版不分发桌面或手机安装包。

**Highlights (English)**

Version `v0.9.3` improves warehouse selection, purchase totals, cash balances, customer reconciliation and setup guidance. The installer pins all three images from commit `aac3b7b39d424a641fb5e062066b56b7af3a6f49`.

## v0.9.2

本版修复登录成功后仍停在登录页，以及通过带端口的地址访问时收不到实时推送的问题。

- 账号登录和扫码确认后，系统会按新身份重新选择首页。带有有效回跳地址的账号登录仍会返回原页面。
- 实时连接将浏览器访问的主机、端口和上游转发的协议交给账本核对。开业检查和只读接口权限保持不变。

安装器使用[官方托管机构建的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/50729948756)，对应本仓提交 `6060149b579bc04033be94e81064e100519c4dc0`。镜像地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `4a52de19c4a394fb99863ee4272e387dfc426687980625672d926aa4b5fa588f`。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.9.2 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.2 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.2 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

**已知限制**

使用外部反向代理时，请保留访问地址中的端口，并由可信入口传递实际访问协议。本版不分发桌面或手机安装包。

**Highlights (English)**

Version `v0.9.2` fixes stalled navigation after sign-in and restores real-time updates when the site URL includes a port. The installer pins all three images from commit `6060149b579bc04033be94e81064e100519c4dc0`.

## v0.9.1

本版简化了新站开业流程，更新了单据附件、退货、报表、工作台和手机页面。账本、通用运行时和网页入口都来自本仓提交 `c9623f3a5451daf84995b5d864d25d6318e64f8b`，按固定摘要从公开 GHCR 拉取。三件镜像的地址、镜像摘要和配置摘要见发布附件 `manifest.json`，清单的 SHA-256 为 `34807c0a855a9d0d05161fcaa55b6f580b138a7214ee95170a81dfcdfb101ff6`。

**主要变化**

- **开箱不再卡在恢复演练。** 装完由管理员显式批准一次（`restart --open-business --approve open-business:<plan_hash>`）即可登录录入；新站给 72 小时宽限，截止时间写进安装状态并在 `/backup-status.json` 显示，重启不重置。
- **备份断了只提醒、不拦写。** 取消“异地备份租约过期只读降级”；宽限过后异地备份 72 小时没成功（或本机备份失败），公开状态 `status` 置为 `failed` 让管理页挂红条，并给值班台落一条“备份提醒”待办。收件与值班台服务号不再看任何备份租约，只在停站维护或未开业时关闭。
- **补齐正式态每晚本机备份。** 开放业务时自动装好并启用 `bizhub-backup.timer`（运维自写的同名定时器不动）；每次备份先在本机留一份官方 `bench backup --with-files` 备份集（默认保留 7 份，可在 `/etc/bizhub/backup.env` 改目录与份数），配了 `/etc/bizhub/restic.env` 就把同一份再加密上传异地。
- **三个状态分开显示。** `bizhubctl status` 与 `/backup-status.json` 分列本机备份、异地上传、恢复演练；`verify-offsite-drill` 成功后自动记进状态并给出大白话结果说明，`--accept-drill` 旧入口保留兼容。
- **外部 AI 能读到账本自带的通用技能。** 只读查询账号经 `/api/v2/mcp` 可调官方 MCP 的 `skills/list`、`skills/get`、`resources/list`、`resources/read`、`resources/directory/read`；只读工具与只读方法名单不变。
- **宿主设了代理也能装。** 安装器本机与容器自检请求一律不走宿主 HTTP 代理（以前免代理名单写网段时会被送进代理返回 502）；拉镜像等外网请求不受影响。
- **零私有词扫描少误伤。** 两个三字母材料词键改为整词匹配（前后不紧邻 ASCII 字母或数字才算命中），常见英文词里碰巧含这几个字母不再误报；其余键照旧按子串拦截。
- **企业配置认两个新开关。** `set-profile` 可写 `enabledBlocks`（业务块按需显示，不写等于全开）和 `scanDirectSubmit`（扫码直提，不写按关）；名单明确列出 `hr` 时顺带装 ERPNext 官方人事应用，只装不卸。
- **安装器兼容两种镜像来源。** 保留对原有外部构建来源的识别，支持本仓 `generic-images.yml` 在主线或版本标签上的构建。
- **端到端脚本的私有词比对与其他三处同口径。** 两个材料词按整词判，其余键照旧按子串拦截。
- **桌面端换成成熟的打包与更新组件。** 弃用已停更的 Squirrel 和自写更新器，改用 electron-builder（Windows NSIS 安装包、macOS dmg/zip）加 electron-updater；显示名和应用标识不变，老用户不用重新登录。发布时继续附老格式 `desktop-update.json`，0.1.37 可一键升到新安装包，新安装包会先静默卸掉旧 Squirrel 程序。桌面工作流收成一条，只用 GitHub 官方托管机。
- **通用底座源码真开源，三镜像改由本仓自己构建。** 后端、前端、账本扩展包与构建配方放进 `core/`（上游单向导出）；`generic-images.yml` 只在 GitHub 官方托管机上构建三镜像，清单与三镜像各带来源证明并当场验签。
- **安装器使用本仓镜像。** 本版锁定[托管机构建并验签的三件镜像](https://github.com/kingcharleslzy-ai/bizhub-bos/actions/runs/50560029597)，底座为 Frappe 16.67.0、ERPNext 16.64.0 和 HRMS 16.61.0。

**核验方法**

在官方仓库的固定版本目录中运行。两份证明都应来自发布标签对应的提交。

```bash
git checkout --detach refs/tags/v0.9.1 &&
python3 scripts/verify_checksums.py &&
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.1 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners &&
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos \
  --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml \
  --source-ref refs/tags/v0.9.1 --source-digest "$(git rev-parse HEAD)" --deny-self-hosted-runners
```

**已知限制**

请在管理员开放业务后再开启云端值班。桌面客户端和手机 App 仍在内测，本次发布不分发客户端安装包。

**Highlights (English)**

Version `v0.9.1` introduces one-step administrator approval for opening a new site, nightly local backups and on-demand restore drills. It pins three publicly built images from commit `c9623f3a5451daf84995b5d864d25d6318e64f8b` and includes fixes for attachments, returns, reports, the workbench and mobile web pages.

## v0.9.0

公开正式通用版 `v0.9.0`。三件通用镜像从最新精修主线一次重打并按 `@sha256:` 固定摘要从公开 GHCR 匿名增量拉取，同源于通用底座提交 `5f35bf867411`（完整提交号 `5f35bf8674112d143c0c28000ebc2546657309e7`），镜像来源清单 `install/manifest.json` 的 SHA-256 为 `79070b3dd0f54f6e1c76c6e8c8f99716739c350615dfc0b924c9a435c33fc8b3`，随本版一起由 GitHub 制品证明签名。

**亮点**

- **全站电脑端视觉精修与对齐收口。** 电脑网页端全站共用组件、表格字号间距、操作栏、状态标签与卡片边线统一精修对齐，常用页面视觉层级更清晰。
- **通用底座薄壳化与原生单据编辑。** 卸掉多余自造中间壳，回归 ERPNext 原生单据、字段与打印链路，内置 26 项官方设置只读对照索引，优先用账本自带标准开关和角色配置解决企业需求。
- **外部 AI 引导开账与原生成员分级账号权限。** 提供 `/app/llms.txt` 公开只读引导索引；完成异地加密备份恢复演练解锁后，外部 AI 直连原生 `POST /api/v2/mcp` 与 `POST /api/bots/mcp`，100% 交回 ERPNext 原生账号与岗位角色分级控权（老板/管理员账号拥有全权，员工账号按岗位受限，定制利润与成本报表按财务/管理员角色隔离），彻底移除网关越权手工白名单与限时维护窗口外壳。
- **彻底拆除通用版硬配额与过度安全审查重壳。** 移除每日调用次数、单并发排队、本地用量双账本死锁等自造硬配额限制（保留非阻塞软统计与防死循环轮数护栏），恢复站内总管快模型、长对话工具结果压缩与录入工作台拍照/语音/文本智能预填。
- **多工人并存、国内模型直连与官方数电票畅通解析。** 支持单机按需同时开启多渠道收件（企业微信、飞书、钉钉、IMAP 邮箱）、自动读单与云端值班，解绑老微信群强锁，支持客户直连 DeepSeek / Kimi / 通义千问等国内大模型接口并恢复通用值班台只读查账与第一级数据配置待办处理能力；外来文件解析完整兼容国家税务局官方数电票内嵌税务 XML 的 PDF、常规 Excel/WPS 表格与高像素手机拍单照片。
- **老板专属跨表只读 SQL 与上线后 72 小时备份宽限只读降级。** 安装与扩展升级时自动为物理只读数据库小号动态授予业务主表、明细子表及定制业务表只读权限（硬排除认证、会话与薪酬隐私表）；首次上线前仍须通过异地加密备份恢复演练（支持 SFTP 自定义端口与常见 restic 远端仓库），已上线站点备份租约放宽至 72 小时宽限期（满 24 小时顶栏提醒，超 72 小时仅拦写新账、照常放行登录与只读看账导出）；消除维护中断永久锁死状态，支持重启/升级/备份自愈恢复；内网模式放行异地组网网段（`100.64.0.0/10`、`fc00::/7`）并自动适配局域网 HTTP 登录凭证。
- **同机隔离恢复演练、离线 `.pth` 私有扩展叠层与跨表结构升级快照保护。** 支持在空闲内存充足（`>= 2.5 GiB`）的同机三容器隔离栈中做异地恢复演练、定制扩展包自检与跨表结构升级预演，中断或失败时可从持久冻结快照确定性还原。
- **桌面端固定简体中文。** 桌面客户端界面与原生菜单默认语言固定为简体中文（`zh-CN`）。

**三镜像固定摘要清单**

| 组件 | 公开镜像固定地址（`registry_ref`） | 清单摘要（`oci_digest`） | 配置摘要（`config_id`） |
| --- | --- | --- | --- |
| `erp`（账本） | `ghcr.io/kingcharleslzy-ai/bizhub-erp@sha256:6b244cb85cceee68f5d6e8fa397d27fc50ef21ff34fd5b0e4e6f274a6a188c43` | `sha256:6b244cb85cceee68f5d6e8fa397d27fc50ef21ff34fd5b0e4e6f274a6a188c43` | `sha256:da62a72182d1c15f4f0f62bb4bf97c22558191f1a2c70ac8f93ed78b3b7deeb5` |
| `runtime`（通用运行时） | `ghcr.io/kingcharleslzy-ai/bizhub-generic-runtime@sha256:8cd531074ebb90f5b1bfd4399b55d65f193ef40449b923304565eb7898514e5b` | `sha256:8cd531074ebb90f5b1bfd4399b55d65f193ef40449b923304565eb7898514e5b` | `sha256:58ea80841c6ba6dfd18d101f9cdc170afd2e340d7926232ce96867fba4e4a771` |
| `edge`（网页入口） | `ghcr.io/kingcharleslzy-ai/bizhub-generic-edge@sha256:981a97fa63d6f0b5d9f10c51419660573d604082a0b3221ee3228b78267078d8` | `sha256:981a97fa63d6f0b5d9f10c51419660573d604082a0b3221ee3228b78267078d8` | `sha256:4cbb325c325e51ced2a5c20b54fa5808dd3420b091bd88f01712b1c2e98f88b7` |

**核验方法**

```bash
git checkout v0.9.0
python3 scripts/verify_checksums.py
gh attestation verify install/CHECKSUMS.sha256 --repo kingcharleslzy-ai/bizhub-bos --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml
gh attestation verify install/manifest.json --repo kingcharleslzy-ai/bizhub-bos --signer-workflow kingcharleslzy-ai/bizhub-bos/.github/workflows/release-e2e.yml
```

**已知限制**：值班工人仍须在异地备份和恢复演练解锁访问之后再开启；桌面客户端与手机 App 仍是内测；`v0.8.0`、`v0.3.0` 及各历史预览版标签照旧保留。

**Highlights (English)**

- Generally available generic release `v0.9.0` ("必知 · BizHub BOS v0.9.0"). All three images (`bizhub-erp`, `bizhub-generic-runtime`, `bizhub-generic-edge`) are rebuilt in lockstep from generic core commit `5f35bf867411` (`5f35bf8674112d143c0c28000ebc2546657309e7`) and pulled anonymously from public GHCR by immutable `@sha256:` digest. Attested `install/manifest.json` SHA-256: `79070b3dd0f54f6e1c76c6e8c8f99716739c350615dfc0b924c9a435c33fc8b3`.
- Site-wide desktop web visual polish, thin-shell generic core with native ERPNext document editing, 26-item ERPNext v16 official settings reference index, `/app/llms.txt` onboarding, and 100% native ERPNext role-scoped permissions across `/api/v2/mcp` and `/api/bots/mcp`.
- Full removal of artificial hard daily/concurrency quota shells and over-restrictive gateway whitelists: restores fast auxiliary supervisor routing, long-turn tool compression, AI entry prefill, multi-worker coexistence (`channel_intake`, `generic_reader`, `cloud_duty_desk`) with direct domestic LLM keys, official Chinese e-invoice embedded-XML PDF & Office spreadsheet parsing, owner-scoped cross-table read-only SQL (`bizhub_ai_ro` across main, child, and custom business tables), 72-hour live backup lease grace with read-only degradation, self-healing `maintenance_interrupted` recovery, and CGNAT/ULA private mesh networking.
- Same-host isolated 3-container encrypted offsite restore drill (`>= 2.5 GiB` free RAM guard), offline `.pth` customer-pack overlay with role-isolated cost reports, cross-schema upgrade rehearsal with persistent frozen snapshot restore, and desktop client locale pinned to Simplified Chinese (`zh-CN`).

## v0.8.0

首个正式通用版。本版起品牌为「必知 · BizHub BOS」，安装器只认新仓库地址 `kingcharleslzy-ai/bizhub-bos`。

**亮点**

- **按层增量拉取三镜像。** 账本（`bizhub-erp`）、通用运行时（`bizhub-generic-runtime`）、网页入口（`bizhub-generic-edge`）三件全部从公开 GHCR 按 `@sha256:` 固定摘要匿名拉取，只下载缺的层，不再下整包。三件同源于通用底座提交 `360724781273`，镜像清单 SHA-256 为 `ef88e74a923fc6433edd72bb123e0c2406441babbd193294ee5a9dd7339f7844`，随本版一起签名证明。
- **通用开箱和老板五数。** 系统内开箱向导；老板五个数一屏看，每个数都能一路追到原始单据。
- **数电票、多渠道收件、工作台与权限闭环。** 数电票解析并和采购、销售单配对；邮箱和企业 IM 收件只出候选；要人确认的事统一进工作台，读、写、审批各按角色核权。可选工人默认全部关闭，按批准的计划逐个开启。
- **手机液态玻璃端。** 苹果 iOS 液态玻璃质感的手机网页端。
- **青屿样板 30 天真账六关验收。** 在全新空白机上：10 个容器零内存溢出，30 天整月账逐笔核对 11,377 = 11,377，零 500、零 403，第 4 关老板真实结案和转关注都走通，私有词扫描 0 命中。
- **起步门槛。** 最低安全起步 4 核、8 GB 内存另配 4 GB 交换空间、50 GB 可用硬盘（Ubuntu 24.04 x86_64）。

**已知限制**：值班工人要在异地备份和恢复演练解锁访问之后再开；解锁前开启会停在“暂停领件”、不调用模型。桌面客户端和手机 App 仍是内测；`v0.3.0` 及各预览版标签照旧保留。

**Highlights (English)**

- First generally available generic release, branded "必知 · BizHub BOS". The installer accepts only the `kingcharleslzy-ai/bizhub-bos` origin.
- All three images (`bizhub-erp`, `bizhub-generic-runtime`, `bizhub-generic-edge`) are pulled anonymously from public GHCR by immutable `@sha256:` digest, layer by layer. They share generic core commit `360724781273`; the attested image manifest has SHA-256 `ef88e74a923fc6433edd72bb123e0c2406441babbd193294ee5a9dd7339f7844`.
- Generic onboarding, the owner's five key figures with drill-down to source documents, e-invoice matching, multi-channel intake, and a role-checked workbench. Optional workers stay off until an approved plan enables one.
- Liquid-glass mobile web pages.
- Qingyu sample acceptance on a blank host: 10 containers with zero OOM, a full 30-day ledger reconciled 11,377 = 11,377, zero HTTP 500 or 403, and zero private-term hits.
- Minimum safe baseline: 4 CPU cores, 8 GB RAM plus 4 GB swap, 50 GB free disk on Ubuntu 24.04 x86_64.
- Known limitations: enable cloud duty only after the offsite backup drill activates access; before that the worker stays blocked and never calls a model. The desktop client and mobile apps remain internal betas.

## v0.8.0-preview.3

- The supervisor streams progress as it checks the ledger. Choose minimal, summary (default), or full detail.
- The generic runtime uses ERPNext for business records and master data. It removes the legacy business database and the Agents SDK dependency.
- The bot MCP endpoint is stateless.
- **Known limitation — leave cloud duty off (the default).** In an isolated upgrade, ERPNext denied the read-only account access to task comments (HTTP 403), so the worker failed its health check. Activation awaits a separate task service identity in Wave 0. Do not grant extra permissions to the query account.

## v0.8.0-preview.2

- Advance all three immutable public container images in lockstep from generic core commit `873f52c3555b4880dd95628a5f8eb33b20ac5fd1` (CP-5 + Gate-B zero hits across `bizhub-common`, `bizhub-deploy-base`, `bizhub-frontend-generic`, and prebuilt static `dist/`):
  - **Clean Core Step 3 (`bizhub_erp` `-38.2%`)**: ships the slimmed generic ERPNext extension package (`ghcr.io/kingcharleslzy-ai/bizhub-erp@sha256:698d1e6e04f05f07c296144159cffbda7804cd7af4208a168305dbd25107693e`) with externalized non-blocking soft attention and UI direct-read compatibility.
  - **Agno v3 Supervisor High-Accuracy Query Upgrade (Batch 1 + Batch 2)**: ships native report catalog/filter discovery (`erp_search_reports`, `erp_get_report_meta`), pooled ERPNext reads, upgraded `readonly_compute` sandbox (`Decimal`/`lambda`/`date`/`print`/`type`), duplicate-call loop guards, and controlled read-only cross-table SQL (`erp_readonly_sql` with `PyMySQL` + `sqlglot` AST whitelist).
  - **Automatic Least-Privilege MariaDB Read-Only Account (`bizhub_ai_ro`)**: pairs with `#113` so `bizhubctl` automatically provisions and verifies single-DB `SELECT`-only `bizhub_ai_ro@'%'` (zero host `3306` exposure) and refreshes grants across `install`, `update`, `backup`/`restore`, and `rollback`, while preserving empty-`ERPNEXT_READONLY_DB_URL` graceful degradation.
  - **Group-Message Reliability & Preview Parity**: includes upstream timeout/recall fixes and aligned preview truncation/threshold semantics.
- Keep `desktop/`, `mobile/`, desktop release workflows, and stable `v0.3.0` untouched.

## v0.8.0-preview.1

- Replace the legacy single-container SQLite demo server (`app/frontend`, `app/runtime`, `app/vendor`) with a three-layer immutable public container stack:
  - ERPNext v16 + generic `bizhub_erp` (`MariaDB 11.8` + `Redis 6.2`) via pinned public GHCR digest;
  - Generic BOS AI/gateway runtime (`BIZHUB_RUNTIME_PROFILE_ID=generic`, Agno v3 team catalog, 3×3 rule-map with `private_code=0`, zero `erpnext_apps/` source files);
  - Prebuilt generic static frontend + unified Nginx edge container (`BIZHUB_DESKTOP_PROFILE=generic`, zero target-host Node/Vite build).
- Upgrade `bizhubctl` for full ERPNext + Generic BOS lifecycle governance (`preflight`, `plan` with 64-char `plan_hash`, TTY-only `install`, `verify` with Linux cgroup v2 readback, MariaDB + site files `backup`/`restore`, `update`/`rollback`, idempotency, and `uninstall --retain-data`).
- Upgrade `release-e2e.yml` and `tests/ubuntu_release_e2e.py` to rehearse full 9-step procurement/production/sales business flows with `tabGL Entry` debit-credit balance `0.00` on disposable GitHub-hosted Ubuntu 24.04 x86_64 hosts.
- Preserve `desktop/`, `mobile/`, desktop release workflows, and stable `v0.3.0` unchanged.

## Unreleased

- Security: upgrade FastAPI to 0.160.0 so Starlette moves from 0.47.3 to
  1.10.0, fixing the published Starlette advisories listed in #55 (Range-header
  CPU exhaustion, Host-header injection, unbounded form fields, Windows UNC
  `StaticFiles`); also bump certifi, setuptools and the dev-only pytest. All
  four locks pass `pip-audit`.
- Security: the administrator login backs off after five consecutive failures
  from the same client and username (doubling wait, capped at 15 minutes,
  `429` with `Retry-After`), verifies the password off the event loop, and the
  Caddy example now only admits listed source addresses (#54 item 1).
- Desktop 0.1.33 authenticates the cloud Workspace before its first page
  load, keeps remembered sessions on failed startup checks, and saves
  same-account Workspace sign-ins when desktop keep-login is enabled.
  The account's Workspace cache survives restarts and is cleared on logout.
- Sign and notarize internal macOS updates with Developer ID (Apple ID
  notarization) and also publish a stapled DMG; the in-app update payload
  stays the ZIP, and Windows is unchanged.
- Allow business workspaces (allowed cloud origins or the local Runtime origin)
  to capture audio only, for push-to-talk; video and every other permission
  stay denied and the Shell window still denies all permissions. macOS builds
  declare `NSMicrophoneUsageDescription` and the `device.audio-input`
  entitlement and ask for microphone access on first use.
- Preserve the native application menu on macOS and Linux while continuing to
  remove it on Windows, where update access remains available in the tray.
  Desktop version advances to `0.1.19`; Runtime Pack, Profile, Owner, writer,
  schema, and business data are unchanged.
- Remove the native application menu on Windows while retaining update access
  in the tray. The Shell and hosted Workspace now use fixed viewport roots with
  explicitly owned inner scrolling, so resizing no longer creates an extra
  document-level horizontal or vertical scrollbar. Desktop version advances to
  `0.1.18`; Runtime Pack, Profile, Owner, writer, schema, and business data are
  unchanged.
- Publish `bizhub-common` digest `sha256:71e4df905ad6d59ab6a028f011f356da90ecca78cebcdcd43ad87b00a22fa112`
  from private source commit `7c9265d61e23fd9d7051a0df89adacb6cebd1e54`
  as Generic Web `0.7.0-preview.2` and Desktop `0.1.17`. The macOS and
  Windows Runtime trust records must bind this exact digest; release metadata
  changes continue to use the short CI path while actual Runtime packaging
  still runs once per platform.
- Fix macOS update finalization to remove the verified rollback application
  bundle through Electron's unpatched `original-fs` implementation. Electron's
  patched filesystem treated `app.asar` as a virtual directory and could leave
  a small archive stub plus `pending-macos-update.json` after a successful
  upgrade. Exact destination, version, and pending-record validation remains
  unchanged, and the pending marker is removed only after the rollback bundle
  has been deleted. A real-ASAR Electron regression test covers the production
  failure mode. Desktop version advances to `0.1.16`; Runtime Pack, SQLite
  schema, migration, Profile, Owner, writer, customer modules, and formal data
  remain unchanged.
- Add the Generic Pack C system-candidate view without adding a new top-level
  page or mutation API. Once confirmed priority, actual process, responsible
  role, and source-observed material are present, the existing Runtime Owner
  projects readiness, reusable active Generic capabilities, any isolated
  customer-private scaffold candidate, and the three human-readable review
  steps into the existing improvement-opportunities page. The upstream isolated
  Builder re-verifies trusted Blueprint acceptance and emits only a strict
  in-memory candidate; it is Catalog-only and absent from both Runtime Profiles.
  Every write, Profile, Registry, migration, installation, and deployment flag
  remains false. No business table, route, Runtime module, migration, or writer
  is added. Desktop version advances to `0.1.15`, packaging the completed Pack
  A/B/C customer co-build flow for the existing internal update channel.
- Extend the Generic first-entry candidate with a resumable Pack B co-build
  workspace. After the authenticated user enters the one bound company
  Workspace, the existing Generic Runtime Owner asks one plain-language
  question at a time, accepts unknown/deferred/skipped answers, records bounded
  material observations, and projects dialogue, knowledge, pending confirmation,
  improvement opportunities, a first inspectable candidate, and a read-only
  successor handoff. The Desktop exposes the same four customer views and keeps
  experience cards visibly suggestion-only. No business table, module, Profile,
  migration, knowledge database, or writer is added; no formal business write,
  module activation, Runtime self-modification, or deployment is authorized.
  Account registration, cloud provisioning/invitations, arbitrary file/OCR/table
  parsing, model inference, Blueprint compilation, and a module Builder remained
  outside that Pack B candidate; Pack C adds only the isolated non-executable
  system-candidate mechanism described above. Pack B ships with Desktop
  `0.1.15` as part of the same bounded customer co-build flow.
- Add the Generic first-entry candidate on top of the existing unified Desktop
  login, signed cloud discovery, explicit local-company creation, and single
  Runtime authority. A new Workspace is bound to one stable identity and keeps
  every business API/menu closed until the authenticated user explicitly enters
  it; restart resumes the same stage. The state reuses the existing kernel audit
  Owner and adds no migration, business table, module, or writer. The empty
  system now explains data location and offers a few plain-language first tasks
  instead of opening on a zero-filled dashboard. Pack A ships with Desktop
  `0.1.15`; it does not implement registration, cloud provisioning/invitations,
  or a module Builder.
- Keep GitHub as the first artifact source, but treat 30 seconds without any
  response or download progress as a stalled transfer and retry the
  byte-identical artifact mirror immediately. The existing 30-minute total bound,
  GitHub-only Manifest authority, filename, byte-count, and SHA-256 checks stay
  unchanged. Desktop version advances to `0.1.14`; Runtime Pack, SQLite schema,
  migration, Profile, Owner, writer, account directory, private business rules,
  and formal data remain unchanged.
- Make the GitHub Release `desktop-update.json` the sole update metadata
  authority and retain the mirror only as a same-file fallback; encrypt remembered
  cloud and local sessions with Electron `safeStorage`, migrate plaintext
  `saved-accounts.v2.json` once, replace the account file atomically, and reject
  guest writes to device preferences. Runtime Pack, SQLite schema, migration,
  Profile, Owner, writer, directory mapping, private business rules, and formal
  data remain unchanged. Desktop version advances to `0.1.13`.
- Simplify the logged-out card further by removing its decorative `BH` /
  `BizHub Desktop` lockup and replacing the previous green emphasis with the
  warm charcoal, neutral surface, and restrained brass accents used by the
  formal business workspace. Authentication, guest, Generic Local, update,
  Runtime, and data-authority behavior remain unchanged. Desktop version
  advances to `0.1.12`.
- Replace the wide unauthenticated Desktop header with an integrated native
  title area, a bundled customer-neutral blurred workbench background, and one
  compact login card. A selected saved account now asks only for its password;
  `切换账号` expands the account field and saved-account picker. Repeated login,
  guest, and data-boundary copy is removed while update, guest, Generic Local,
  automatic-login, and password-routing behavior stays unchanged. Desktop
  version advances to `0.1.11`; Runtime Pack, SQLite schema, Profile, migration,
  Owner, writer, directory mapping, and production data remain unchanged.
- Prefer immutable GitHub Release files for Desktop downloads while retaining
  the byte-identical mirror-hosted artifact as a validated `fallback_url`.
  Existing clients ignore the optional field and use GitHub immediately; this
  release retries the Aliyun mirror only after the GitHub download fails, with
  the same filename, kind, byte count, and SHA-256 checks. Desktop version
  advances to `0.1.10`; Runtime Pack, SQLite schema, Profile, migration, Owner,
  writer, directory mapping, and production data remain unchanged.
- Add one bounded Desktop preferences file and narrow preload bridge for system,
  light, or dark appearance, standard or compact density, 90/100/110% zoom,
  close-to-background or explicit quit, launch at login, and automatic client
  update checks. Defaults preserve the existing behavior, preferences persist
  across restarts, and the real Electron account-flow smoke covers theme apply,
  restart persistence, close-to-background, guest cleanup, and account/session
  boundaries. Desktop version advances to `0.1.9`; Runtime Pack, SQLite schema,
  Profile, migration, Owner, writer, directory mapping, and production data
  remain unchanged.
- Prefer the versioned BizHub Desktop manifest and artifacts from
  the configured mirror, while retaining the immutable GitHub Release as a full
  metadata and download fallback. A stale mirror cannot hide a newer GitHub
  release, and an artifact fallback is accepted only when filename, kind, byte
  count, and SHA-256 exactly match. Desktop version advances to `0.1.8`; Runtime
  Pack, SQLite schema, Profile, migration, Owner, writer, directory mapping, and
  production data remain unchanged.
- Make the guest settings boundary independent of navigation order by tagging
  the semantic settings button with `data-page="settings"` and hiding that
  stable selector instead of `nav button:last-child`. Clarify that closing the
  window only sends Desktop to the background, while leaving the sample room or
  fully quitting resets it. Account-flow coverage now proves guest state survives
  close-to-background, exits cleanly, and is absent after full quit and restart.
  Desktop version advances to `0.1.7`; Runtime Pack, SQLite schema, Profile,
  migration, Owner, writer, directory mapping, and production data remain unchanged.
- Add a credential-free `游客体验` sample room beside the unified login form.
  It creates a disposable Generic instance outside the formal `local-instance`,
  seeds customer-neutral master data, procurement, sales, and inventory only
  through the existing Owner preview/apply APIs, and removes the entire demo
  instance on exit or application quit. It never queries the account directory,
  saves an account, contacts a customer service, or changes Runtime Pack,
  migration, Profile, Owner, writer, or production data. Desktop version
  advances to `0.1.6`.
- Gate the visible Generic Local creation form at final confirmation. Expanding
  the form remains offline and write-free, but `明确创建并进入` now performs a
  fresh account-directory lookup and permits bootstrap only after an explicit
  `not_found` with no existing local instance. Cloud, registered-without-
  Workspace, network, timeout, response, and signature outcomes fail closed
  without changing a saved cloud account. Desktop version advances to `0.1.5`;
  Runtime Pack, SQLite schema, Profile, migration, Owner, writer, directory
  mapping, and production data remain unchanged.
- Keep the combined account/password login screen while adding one always-visible
  `创建本地账号` action. It opens the existing explicit Generic Local setup
  inline without querying the enterprise directory or creating data before
  confirmation. Desktop version advances to `0.1.4`; Runtime Pack, SQLite,
  Profile, migration, Owner, writer, account mapping, and production data remain
  unchanged.
- Make the combined login surface the single visible client-update status area.
  Available, downloading, downloaded, and installing states receive one compact
  non-blocking emphasis near the account form; cloud/PWA hot refresh remains a
  separate shared frontend mechanism and never creates a second Desktop prompt.
  Desktop version advances to `0.1.3`; Runtime Pack, SQLite, Profile, migration,
  Owner, writer, directory mapping, and production data remain unchanged.
- Keep cloud and Generic Local Sessions alive when the main window is closed on
  macOS or Windows. Closing now hides the window; Dock activation, the Windows
  tray, or launching BizHub Desktop again restores the current Workspace.
  Explicit quit remains the only path that stops the process and local Runtime.
- Integrate the macOS window chrome into the customer-neutral Desktop surface.
  Cloud Workspaces receive a narrow, origin-bound preload for version, update,
  and account-switch controls; it exposes no filesystem, credential, customer,
  or data authority. Generic Local keeps a small safe top inset on macOS.
  Desktop version advances to `0.1.2`; no Runtime Pack, Profile, SQLite,
  migration, Owner, writer, directory mapping, or production service changes.
- Add the small Desktop-U1 internal updater. The customer-neutral Shell checks
  versioned GitHub Desktop releases after startup at a bounded interval, downloads the native
  artifact in the background, enforces the declared byte count and SHA-256,
  and offers one restart action from the native menu or login screen. Generic
  Local creates a verified backup and stops its Runtime
  before installation; cloud mode never changes customer data. macOS retains
  the previous app bundle until the new version starts, while Windows hands off
  to the existing Squirrel Setup. No business module, Profile, migration,
  Owner, writer, production service, or private customer code changes.
- Complete Desktop-L1 as one private-project product slice. One account/password
  form now routes an exact existing local account to Generic Local and every
  other account to the signed cloud directory; only a confirmed directory 404
  can offer first-time local creation, and only when this machine has no local
  instance. Cloud and local accounts share one remembered-account switcher.
  Desktop stores revocable time-bounded tokens in a `0600` file and never stores
  passwords; existing W1 cloud tokens migrate automatically.
- Replace the Generic Local placeholder with a usable modular workspace for
  overview, master data, procurement, sales, inventory, and minimal settings.
  Reads use bounded delivery projections; writes still use the existing typed
  preview/apply Owners, with an explicit source-evidence reference required for
  procurement and sales. Password change increments administrator `auth_version`
  and invalidates every older local session without a SQLite migration.
- Keep the cloud WebContentsView hidden while Desktop performs the first
  same-origin authentication, then reveal the authenticated Workspace at full
  content height without a second Desktop title bar. The Workspace's existing
  `/api/auth/logout` action now also clears Desktop's remembered token and
  returns to the combined account/password form, so cloud users have one logout
  control. Generic Local layout and every business-data boundary are unchanged.
- Replace the two-step cloud entry with one account/password form. The directory
  still receives only the account identifier; after validating exactly one
  signed Workspace, Desktop sends the password only to that same-origin BizHub
  authentication route and opens the authenticated application directly. “保持
  登录” stores only the server-issued, revocable, time-bounded session token in
  the current OS user's application-data directory; it never stores the cloud
  password and does not depend on Keychain or DPAPI. Restart obtains a fresh
  signed Descriptor and reuses the token without another password request;
  explicit logout revokes and removes it. Generic Local, SQLite, migrations,
  Owner, writer, account mapping, and cloud password rules are unchanged.
- Split Desktop-R1 into secret-free synthetic CI, a protected production
  signing-candidate workflow, and a separately protected exact-Artifact publish
  workflow. The candidate ends with a deterministic release-plan SHA for Owner
  approval; publication cannot rebuild or re-sign and must read back an
  immutable GitHub Release. Protect `main` with the two native R1 checks.
- Sign every previously unsigned Windows Runtime PE, including
  `bizhub-runtime.exe`, regenerate release-specific Runtime Manifest/trust, and
  require all packaged/installed PE signatures to be valid. Add native macOS
  and Windows vN to vN+1 to rollback Generic Owner data/readback evidence while
  leaving automatic updates out of scope.
- Add the Desktop-R1 fail-closed dual-platform release candidate. macOS verifies
  the fixed Generic Pack, signs its Mach-O contents, rebuilds release-specific
  trust, signs/notarizes the Shell and DMG, and reads back both ZIP and mounted
  DMG. Windows reuses the approved D3 Squirrel/Runtime chain, requires
  Authenticode, and repeats install/Owner/uninstall data-preservation evidence.
  Synthetic branch runs cannot tag or publish; production is manual-only and
  requires exact public `main`, a version-matching immutable tag, real publisher
  credentials, an owned neutral 443 directory, and explicit `publish=true`.
- Replace the vulnerable Forge extraction transitive with a bounded,
  path-confined BSD-compatible implementation and use a bounded PowerShell
  extractor for the fixed Windows Runtime archive. The complete Desktop npm
  audit is now clean at the release threshold without changing the approved
  Runtime Pack or product authority.
- Treat Workspace Descriptor expiry as connection admission only: every cloud
  open still revalidates signature and expiry, but an already-connected Runtime
  Session is no longer closed when the short Descriptor TTL elapses. Disconnect
  plus stale-envelope reopen fails with `profile_expired`; a fresh directory
  lookup can issue a new Descriptor and reconnect. The real Electron account
  flow now proves all four short-TTL states in development and packaged builds.
- Configure Desktop-W2 with one customer-neutral HTTPS account-directory
  transport and one bounded Ed25519 public trust root. Customer account hashes,
  Workspace URL/Profile mapping, and signing private key remain deployment-only;
  the Shell still sends no password and contains no customer identity. The
  initial `nip.io:8443` transport runs on the existing US operations VPS with a
  source-IP-restricted origin path; it is a configured checkpoint and must move
  to an owned neutral domain on standard port 443 before broad public distribution.
- Add the Desktop-W1 account-to-Workspace product-flow candidate. The public
  Shell submits only an account identifier to a generic HTTPS directory,
  verifies returned cloud Workspaces against the packaged Ed25519 trust root,
  requires signed cloud runtime/data authority, and leaves password validation
  to the selected cloud or local Runtime. Confirmed unknown accounts still
  require explicit local setup; directory and cloud failures create no SQLite
  fallback. Production directory, signing keys, real account mapping, merge,
  signing, and publication remain separately gated.
- Bound account-directory receipt itself to one 10-second fetch/body/parse/
  validation deadline and abort streaming bodies above 64 KiB; make only the
  latest main-process lookup generation eligible to replace active Workspaces.
  Use non-persistent cloud Session partitions and prove across a real Electron
  restart that Cookie, localStorage, and cache do not survive. Account lookup
  remains discovery rather than authentication, and Generic Local remains an
  explicit option for every installation.
- Merge the externally repaired Desktop-D2 Generic local Runtime baseline to
  public `main`, and begin the separately authorized Desktop-D3 Windows x64
  checkpoint with a platform-bound PyInstaller Runtime, Squirrel.Windows
  lifecycle, signing gates, and install/uninstall data-preservation evidence.
- Complete the Desktop-D3 Windows x64 external-review candidate with a
  deterministic fixed Runtime, read-only Windows parent probe, portable archive
  verification, bounded Squirrel events, Shell/installer Authenticode mechanics,
  installed Owner lifecycle, uninstall data preservation, and zero residual
  processes. A shared signing hook prevents Squirrel from changing the fixed
  Runtime Pack; the synthetic signer and unsigned sidecar remain release
  blockers rather than production authority.

- Add the Desktop-D2 macOS arm64 Generic local implementation candidate. The
  customer-neutral Electron shell explicitly initializes one isolated local
  instance, verifies one fixed PyInstaller onedir and the existing
  `bizhub-common` artifact, binds a random loopback origin and per-launch token,
  and delegates every formal write to the existing Generic Owners.
- Add synthetic local acceptance for first-administrator authentication, Owner
  preview/apply/readback, idempotent replay, tamper failure with zero write,
  online backup validation, restart readback, packaged cloud/local smokes, and
  zero residual sidecar processes. No customer-private Runtime, real data,
  synchronization, background service, Windows local Runtime, signing, or
  publication is authorized.
- Bind the fixed D2 Runtime to an independent raw Manifest SHA-256, Pack tree
  digest, file count, and canonical source-record digest; normalize the
  PyInstaller base ZIP order and reject coordinated file-plus-Manifest tamper.
- Serialize local Runtime start/stop/Cloud transitions behind one lifecycle
  controller, recover only marker-matched interrupted setup state, and add a
  fixed public Generic Runtime archive plus a clean macOS arm64 workflow that
  uploads an unsigned external-review Artifact without regenerating trust.
- Document the proposed BizHub Desktop v0.1 boundary: one customer-neutral
  Electron shell, an explicit enterprise-cloud path, and one new Generic local
  instance without central IAM, customer-private code, direct SQLite access,
  cloud/local synchronization, or an automatic writer switch.
- Add the Desktop-D1 cloud-shell implementation candidate with a hardened
  Electron `WebContentsView`, signed Ed25519 connection envelopes, exact HTTPS
  request origins, isolated persistent sessions, denied permissions/downloads,
  an empty production trust store, and macOS arm64 packaging proof. It contains
  no Python, SQLite, customer-private material, production endpoint, or trusted
  connection key, and it is not published or signed for distribution.
- Add final-package boundary scanning, packaged HTTPS smoke support, and a
  Windows x64 GitHub workflow that verifies the same public shell commit without
  adding a trusted production key or publishing a release. Record the exact
  Forge build-dependency reachability and retain it as a release blocker.

## 0.7.0-preview.1 — 2026-08-23

- Replace the preview image's copied public business implementation with the
  deterministic `bizhub-common` artifact exported from the canonical dual-Profile
  source. The image verifies the exact artifact SHA-256 before extraction.
- Bind artifact id, source commit, tree digest, and `core_artifact_digest` into
  every installation plan, image label, health/profile/system-map readback, and
  derived-image check.
- Deliver the Generic master-data, inventory, procurement, and sales Owners from
  that artifact, with a thin public authentication/configuration adapter rather
  than a second set of business writers.
- Add explicit verified rollback to the installer. Backup, restore, update,
  rollback, restart, no-op replay, resource limits, MCP readback, and retained-data
  uninstall are covered by the Ubuntu 24.04 release workflow.
- Retain the previous public business directory for an independently approved
  retirement step, but exclude it from the new container build and runtime import
  path. Stable `v0.3.0` remains unchanged.
- This preview does not deploy or switch the private reference production system.

Older release evidence remains under [`docs/verification/`](docs/verification/).
