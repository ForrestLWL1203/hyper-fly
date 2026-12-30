# HyperFly

HyperFly 是一个 BTC 永续合约模拟交易系统。它用 Hyperliquid 公开盘口和成交流模拟撮合，让 AI 独立制定交易计划，由本地程序执行风控、成交记账和异常恢复。Dashboard 提供实时观察、人工干预、参数设置与模型管理。

**当前只支持模拟交易。** 不需要钱包即可运行。账户页的 Unified 主账户和 Agent 验证为未来功能预留，当前没有实盘下单入口。模型验证、交易决策和自动复盘可能产生真实 API 费用。

## 快速验证

在 macOS 或 Linux 使用 Python 3.11 及以上版本，进程锁依赖 POSIX `fcntl`。以下命令在仓库根目录执行。离线回放只需 Python 标准库，不连接交易所或模型。

```sh
work=$(mktemp -d)
python3.11 -B -m fly replay tests/scenarios/ioc_partial_stop.jsonl --db "$work/btc.sqlite"
python3.11 -B -m fly verify --db "$work/btc.sqlite"
```

这个合成场景覆盖部分成交、止盈、止损和盘口中断。回放结束应为空仓，现金为 `4992.882`。每次回放使用新的数据库路径。

## 本机启动

构建 Dashboard 需 npm 和 Node.js，推荐 Node.js 22.12+ 或 24。开发机可一次安装所需依赖。

```sh
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-market.txt -r fly/dashboard/requirements.txt -r fly/launcher/requirements.txt
(cd dashboard && npm ci)
python -B -m fly.launcher
```

macOS 也可双击 [launcher.command](fly/launcher/launcher.command)。它会在本机准备独立的运维环境。打开 [Launcher](http://127.0.0.1:8798/)，选择本机和完整发布，按向导检查并准备环境，再部署。默认安装到 `run/launcher/hyper-fly`。本机发布从当前工作区构建，包含尚未提交的源码变更。

1. 在 [Dashboard](http://127.0.0.1:8820/) 确认两个服务的状态。首次安装只启动服务，账户处于待命状态。
2. 在「账户设置」选择 DeepSeek、Qwen、OpenAI 或 Gemini，验证 API Key 并启用模型。引擎确认加载后才允许启动或恢复交易。切换模型或更换已启用模型的密钥时，引擎自动接管新配置，无需重启，交易保持原状态。密钥失效时保留仓位保护和人工操作。
3. 在 Dashboard 右上角启动交易。持仓记录按回合查看委托、成交进度及费用。决策记录展示唤醒、判断和执行结果。委托被接受后，实际成交以账本为准。两页通过 SSE 接收变更并刷新当前页。
4. 「参数设置」分别管理两种风格的风险上限和最新 Root Prompt 下载。切换参数页标签只改变编辑对象。已保存的风控变更从对应风格的下一回合生效。

### 交易状态和人工操作

| 操作 | 引擎行为 |
| --- | --- |
| 暂停 / 恢复 | 暂停新增风险，保留现有仓位管理、减仓和保护。恢复后继续决策。 |
| 人工撤单或平仓 | 由引擎处理并记录执行结果。后续决策收到更新后的账户状态。 |
| 停止并清仓 | 暂停后确认。停止新 AI 请求，由程序撤单并按可成交深度退出。缺少行情或部分退出时保持清仓中，直到账本确认清空。 |
| 顶栏切换风格 | 确认后先撤单、清仓，再切换 Root Prompt 和风控。保留同一账户、权益和历史。原来运行的账户尝试继续运行，暂停或停止状态保持。 |

**Launcher 的停止服务操作不会平仓。** 引擎停机期间模拟止损也会中断。计划停机且不准备留仓时，先在 Dashboard 执行「停止并清仓」，看到「已停止」后再操作服务。模型不可用时，只要引擎和行情正常，程序保护及人工退出仍可工作。

## 交易与复盘

一个部署运行一个模拟账户，同一时间使用一种交易风格。新账户初始资金 5,000 美元，默认保守派，模拟全仓杠杆 5×。下表为 [默认参数](fly/strategies.py)。名义金额随权益变化，次数和仓位数值均为上限。

| 风格 | 首仓名义金额 / 权益 | 最大名义敞口 | 强制减仓线 | 回合计划风险 / 权益 | 逆势加仓 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 保守派 | 20% | 0.60× | 0.66× | 0.5% | 2 次 |
| 激进派 | 100% | 5.00× | 5.50× | 2% | 5 次 |

- **信息输入**　Hyperliquid 为主行情。币安提供补充盘口信息，断流时可降级。经济日历按官方日程提醒，在线更新失败时使用[内置日历](fly/news/schedule_seed.json)补缺。未来 30 天有覆盖但最新变化未核实时显示「缓存」，覆盖不足或重要时刻待确认时显示「缺失」。实时突发新闻不参与主交易流程。
- **决策**　每次唤醒组合固定协议、当前风格的有效 Root Prompt、账户变更、订单和多周期行情。模型可预约 3～15 分钟后复核，默认 5 分钟。1 小时和 4 小时用于判断趋势，12 小时和昨日作背景。5 分钟及以上的波动、量价和当前盘口用于执行和风控。底层仍用分钟数据合成更长周期，1 分钟指标不进入两种交易风格的决策提示或唤醒条件。
- **条件复核**　AI 可用 `watch` 预约关键价位、价差或持仓量变化。短暂命中后保留当时的观察值和时间，单靠条件触发的复核最早在上次有效答复 3 分钟后发出。条件命中不会自动撤单、交易或更新止损。
- **自动唤醒范围**　保守派和激进派都已暂停行情急变提醒。两所涨跌、盘口突变、持仓权益快速回撤或接近止损，不会单独调用模型或打断正在生成的回复。交易事件（含挂单接近后错过）、人工操作、启动恢复和日历提醒仍按原规则处理。行情持续用于撮合和程序风控。预挂加仓单在复核前可能成交，需要新证据时应使用条件复核。
- **回复校验**　回复必须是单个 JSON 对象并原样带回本次快照编号。编号缺失、格式错误或不匹配时拒绝整条回复，最多重取一次最新快照复核。单次回复错误记录在决策详情。鉴权、余额、超时及服务故障另行告警。
- **首仓与加仓**　每轮 `OPEN` 只允许一笔首仓。同一笔委托分次成交、按原授权补差都计入首仓。首成后新增仓位用 `ADD` 或 `MANAGE.add`，每档独立核验加仓风险。开仓可附带多档止盈，只按首仓实成量激活，后续加仓不会重新启用旧目标。
- **区间挂单**　AI 可直接下单，也可在 `ADD.legs`、`REDUCE.legs` 或 `MANAGE.add/reduce` 指定区间。价格上下界 `lo/hi` 和总量 `qty` 用十进制字符串，档数 `count` 至少为 2，有效期 `rest_ttl_ms` 用整数毫秒，`execution` 选 GTC 或 ALO。开仓附带的 `plan.take_profits` 省略执行方式，固定 GTC。程序等距等量拆分，按最小精度分配尾差。无法保持区间、总量和档数时整组拒绝。预审通过后一次提交各档，按实际成交记账。同一毫秒到达的委托按提交顺序处理。
- **执行容量**　为控制撮合耗时并给下次模型请求留出空间，程序在展开前合并核算新单、保留委托与附带止盈。当前容量为 256 笔，超出时整组拒绝，保留原单和保护。撤单、收紧止损和单笔 IOC 减仓或全平不占用这项额度。
- **追加与替换**　已有同类挂单时，AI 必须明确选择 `APPEND` 或 `REPLACE`。替换用 `MANAGE` 指定 `targets` 中的订单或组编号，待撤单确认后重新校验。撤单期间若有成交，放弃旧的替换计划。
- **逆势加仓**　两种风格都按 BTC 数量试行滚动额度。最近 5 分钟的逆势成交、挂单余量和本次申请之和，不超过「当前绝对仓位减去同期逆势成交量」的 50%。分笔成交、撤换和补差沿用原意图。另受整轮次数、名义敞口、成本和止损预算约束。条件合适时，模型会看到一笔按当前盘口测算的加仓示例，包括均价改善和压力退出净损益变化。
- **减仓与重新加仓**　立即减仓获批后先申请撤销全部增仓及补差授权，退出不等撤单回执。被动止盈可预挂，每次实成也撤增仓。撤单在途的成交仍记账。待撤单和减仓在途状态确认后，AI 可依据新盘口重新申请，加仓不能沿用减仓前的旧意图。已付费用、已实现亏损、已用逆势次数及滚动额度均不重置。
- **止盈和主动退出**　是否预挂、挂几档、是否直接吃单由模型判断。即使止盈已挂满，`REDUCE` 或 `MANAGE.reduce` 仍可提交单笔或多笔纯 IOC 部分减仓，共享一个剩余仓位下限。在途其他减仓成交抵扣目标。按整批实成量保留靠近标记价且能整单容纳的止盈，撤掉超量档，撤单途中再成交就再核对。剩余可挂量由模型决定如何使用。挂单、混合委托及改价仍受可挂量约束，显式撤换要等回执。立即全平使用单笔 `CLOSE` IOC。
- **成交复核**　首仓成交后若附带止盈仍在途，普通复核最多等 1 秒合并回执。程序止损即时生效。普通减仓后仍有仓位时，首批成交默认合并 1 秒，随后连续成交按 30 秒窗口合并。其他有效复核可提前带上结果。模型收到实成量、余仓、可挂减仓量、活动委托和当前保护。IOC 未完全执行及防御减仓另有反馈，不因一次成交重复唤醒。
- **防御减仓**　AI 可通过 `MANAGE.trim` 预设一个位于现标记价与全仓止损之间的部分减仓触发价和数量。触发后程序按可用深度执行，其他减仓实成量抵扣目标。未触发时可更新或传 `null` 取消。全仓止损始终优先。触发后的首笔部分成交和完成结果会提醒 AI 复核。
- **撮合与风险**　支持 IOC、ALO、GTC 和组合调仓。GTC 立即吃单部分按 Taker 计费，挂入后被动成交部分按 Maker 计费。首笔成交即建立随仓位变化的程序止损。首仓挂单累计成交达到 90% 时撤余，首成满 30 秒仍低于 90% 时，撤单确认并重新核验风险后最多尝试一次补单。模拟成交受深度、延迟、滑点和费用影响，计划风险不能保证实际损失上限。
- **复盘**　托管模型账户默认开启自动复盘，按平仓样本、间隔和静默期调度。区间按决策和用途归集，拆单不增加决策或回合数，首仓和附带止盈分开统计。复盘读取有限窗口内的证据，可以保留或更新交易准则，不能修改程序风险上限。冷启动模板在 [memory](memory/)，已运行账户从持久化状态恢复。历史明细滚动清理，汇总与恢复状态独立维护。

### 查看模型和 Root Prompt 的表现

引擎自动记录每次实际请求使用的模型、思考档位、交易风格、Root Prompt 和配置版本。无需额外 AI 调用。账户目录的 `status.json` 中，`performance` 为当前观察段。完整报告沿用离线审计，以下示例在项目根目录读取本机默认部署的账本。

```sh
account=run/launcher/hyper-fly/run/account
python3.11 -B -m fly.runtime.audit --out "$account" --db "$account/costs.sqlite" \
  | python3.11 -c 'import json,sys; p=json.load(sys.stdin)["performance"]; print(json.dumps({k:p[k] for k in ("models","versions","periods","excluded")},ensure_ascii=False,indent=2))'
```

- `models` 按风格、供应商、型号和思考档位汇总，`versions` 再区分 Root Prompt、固定模板和风控配置。已平净额含实际成交费用和资金费。迟到资金费回计原回合。AI 调用开销在审计的 `combined` 中另算。
- `rounds` 按计划 ID 保留首笔实际成交的授权模型及参与管理的模型。多个版本共同管理、证据不足、行情不确定或资金费缺失的回合在 `excluded` 单列，不计入单一版本的胜率和盈亏比。未平仓不计胜负。
- `periods` 从实际发出请求时开始，空仓等待也算。按相同时段比较账户权益变化和 Hyperliquid BTC 标记价涨跌，`difference_pp` 为两者相差的百分点。标记价基准不含交易成本、杠杆或资金费。端点缺价时不估算基准，期间断流会标记 `interrupted`。版本汇总的回撤取各连续观察段内的最大观测值。老账本只用已有记录归属，不补造历史基准。

## 从私有仓库发布到 VPS

Launcher 运行在运维电脑上。VPS 使用 root、systemd 和 apt，建议选择系统自带 Python 3.11+ 的 Debian 或 Ubuntu。Dashboard 在 VPS 上按锁文件构建，需满足上述 Node.js 版本。仅更新引擎无需 Node.js。目标机需要能通过 SSH 访问 GitHub，并能获取所需 apt、pip、npm 依赖。

1. 在 Launcher 选择 VPS，填写主机、SSH 端口与独立安装目录，默认 `/opt/hyper-fly`。首次成功登录后，Launcher 在本机自动保存主机公钥，后续连接如密钥变化会在认证前中止。首次连接依赖当时的网络，请确认服务器地址，优先使用已预装的 SSH 登录密钥。首次使用密码接入时，准备环境会安装并验证专属运维密钥。
2. 点击「准备环境」并重新检查。目标机在 `/root/.ssh/hyper-fly/` 生成专属仓库密钥。复制 Launcher 展示的**公钥**，进入 [仓库 Deploy keys](https://github.com/ForrestLWL1203/hyper-fly/settings/keys) 添加，保持 **Allow write access 未勾选**。私钥留在 VPS。运维登录密钥与仓库 Deploy Key 分开使用。详见 [GitHub Deploy Keys](https://docs.github.com/en/authentication/connecting-to-github-with-ssh/managing-deploy-keys)。
3. 再次检查环境，确认 `main` 可读取。检查只验证读取能力，写权限需在 GitHub 核对。首次选择完整发布。可选域名由 Caddy 处理 HTTPS，由 Dashboard 处理网页登录，需要正确的 DNS 及 80/443 端口。无域名时使用 Launcher 运维页生成的 SSH 隧道命令，使用该目标独立的主机公钥记录，不改动系统 SSH 配置。
4. 后续先把代码推送到 `main`，再从 Launcher 选择更新 Dashboard、模拟引擎或两者。**推送不会自动重启 VPS。** 每次发布只拉取一次 `git@github.com:ForrestLWL1203/hyper-fly.git` 的 `main`，两个组件使用同一提交。拉取失败会终止发布，不上传本机工作区。
5. 发布在各自的 `releases/` 目录创建虚拟环境并预检。切换 `current` 前检查账本版本。完整发布先验证 Dashboard 与域名，再切换模拟引擎。单独发布 Dashboard 不重启引擎。若 Dashboard 不支持新引擎的账本，先升级 Dashboard 或选择完整发布。默认安装可通过下列命令核对版本和服务。

```sh
cat /opt/hyper-fly/dashboard/current/REVISION
cat /opt/hyper-fly/runtime/current/REVISION
systemctl status hyper-fly-dashboard.service hyper-fly-runtime.service
journalctl -u hyper-fly-runtime.service -n 100 --no-pager
```

版本回退只恢复服务代码和配置，不撤销已经发生的模拟成交。引擎启动前的切换失败可恢复旧引擎。跨账本版本启动新引擎后，Launcher 禁止自动降级，并保留已验证的 Dashboard。故障时先核对当前提交、进程、账户状态、行情新鲜度与最近一次控制回执，再决定是否重试。

新引擎可以回放旧账本，旧订单沿用原执行规则。新首仓使用 `position_policy=4`，写入后不要用旧版 Launcher 或手动切换到不支持该版本的旧引擎。若只需停用新区间指令，可将 [ranges.py](fly/decision/ranges.py) 中的 `VERSION` 设为 0 并发布。新快照将停用区间简写，已经受理的订单继续由当前引擎管理。

## 数据与安全

### Dashboard 登录

配置域名后，打开 HTTPS 地址，用 Launcher 中配置的账号和密码登录。首次设置密码需 5 个字符以上，最多 72 字节，建议使用独立长密码。即使只运行模拟盘，登录者也可以修改参数、平仓和触发付费调用。更新时密码留空会沿用原验证值，旧版浏览器认证配置会随 Dashboard 发布迁移。直接访问本机回环地址及 SSH 隧道仍沿用本机访问方式。

默认会话最长 12 小时。勾选「保持登录 7 天」可跨浏览器重启保留会话，最长 7 天。更改密码、重启或升级 Dashboard 后需要重新登录。右上角退出会撤销当前会话，不会暂停交易，也不会平仓。

安装目录下的 `run/` 独立于版本目录。`run/account/paper.sqlite` 保存模拟账本，`run/account.control.sqlite` 保存控制状态，账户目录还包含复盘、成本和恢复数据。迁移前停止相关写入或使用一致性备份，保留完整运行目录并保护访问权限。勿在运行中单独复制或删除 SQLite 主文件。

API Key、验证状态和 Agent 材料属于运行环境。本机 Launcher 的目标记录和运维凭据在 `fly/launcher/data/`。这些内容、交易实测数据、日志和构建目录均不进入 Git。密钥如曾出现在聊天或日志中，应先轮换再用于长期运行。

## 开发与测试

| 路径 | 职责 |
| --- | --- |
| [fly/market](fly/market/)、[fly/news](fly/news/)、[fly/wake](fly/wake/) | 主行情、辅助数据、日历和唤醒 |
| [fly/decision](fly/decision/)、[prompts/btc](prompts/btc/)、[fly/models](fly/models/)、[fly/review](fly/review/) | Prompt、模型适配、决策协议和复盘 |
| [fly/engine.py](fly/engine.py)、[fly/risk.py](fly/risk.py)、[fly/store.py](fly/store.py) | 模拟交易、风险控制、事件账本和回放 |
| [fly/deployed.py](fly/deployed.py)、[fly/runtime](fly/runtime/)、[fly/control.py](fly/control.py) | 常驻引擎、状态恢复、控制请求与回执 |
| [dashboard](dashboard/)、[fly/dashboard](fly/dashboard/) | React 前端和独立 Python API 服务 |
| [fly/launcher](fly/launcher/) | 本机运维台、SSH、构建、发布与服务管理 |

```sh
python3.11 -B -m unittest discover -s tests
(cd dashboard && npm run build && node --test tests/*.test.mjs)
sh fly/launcher/web/build.sh
```

部分测试会在回环地址启动临时 HTTP 服务。离线测试使用仓库中的合成样本。Launcher 的前端资源随源码分发，修改 `app.jsx` 后需要执行最后一行以同步 `app.js`。更多开发约定见 [AGENTS.md](AGENTS.md)。
