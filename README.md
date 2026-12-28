# 抖音、小红书本地视频发布

Python 3.11+、系统 Google Chrome 和 Playwright。工具不收费、不限次数，平台规则及审核仍适用。定时由本机到点执行上传，实际提交会晚于设定时间。无需云服务。可选 Bark 会向指定服务发送账号 ID 和状态。

## 本机与服务器初始化

在项目目录运行。换到另一台 Mac 时仅复制源码、requirements.txt 和模板，重新安装、扫码，勿搬运登录目录或把同一任务安排到两台机器。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp -n accounts.example.json accounts.json
source .venv/bin/activate
python -m unittest -v
python cli.py login --account douyin
python cli.py check --account douyin
python cli.py login --account xhs
python cli.py check --account xhs
```

网页授权时备注可留空。name 为本地备注，actual 和 avatar 来自后台可读资料。新增账号复制一项，键用独立小写英文、数字、短横线或下划线，platform 填 douyin 或 xhs。不要复用 ID 或同时打开同一 Profile。扫码成功后在终端回车。check 无头访问上传页，依据创作者导航或上传控件识别登录态，无需昵称匹配。登录失效需手动重新 login。遇到验证即停止自动操作，无自动解题。浏览器和 Bark 直连，浏览器显式禁用代理。需要提醒时在运行前设置 BARK_URL 为包含设备密钥的完整 Bark 推送地址，勿提交密钥。launchd 不继承终端变量，可通过当前用户的 launchctl setenv BARK_URL "$BARK_URL" 设置，注销后需重设。

## 队列

```sh
source .venv/bin/activate
python cli.py enqueue --account xhs --video "$HOME/Movies/demo.mp4" --title "周末好物" --body "实测记录" --tags "好物,日常" --at "2030-01-02 18:30" --dry-run
python cli.py list
python cli.py run-due --dry-run
```

enqueue 演练会回滚，不留下任务。确认后删除 --dry-run 正式入队。省略 --at 表示立即到期，默认上海时间，也接受带时区的 ISO 时间。run-due --dry-run 仅验证已到期任务的账号、文件头与摘要，不开浏览器、不改任务。执行 python cli.py run-due 将真实发布所有到期任务，首次建议只放一条并人工核对后台。python cli.py cancel 1 可取消待发任务 1。

state/jobs.db 保存队列，state/profiles/平台/账号 保存独立登录数据。保护整个 state，不上传或同步。视频保留原路径和内容。进程锁串行执行，按账号和文件 SHA-256 拦截重复。pending 可取消，running 正执行，submitted 仅代表页面提示提交成功，failed 请排查后重新入队。点击后未确认或上次中断会记 unknown 并锁定同视频，先到后台核实，绝不自动重试。首个失败会结束当轮。话题以 #文本 附于正文，平台是否识别为关联话题需核对。测试采用本地网页，未验证线上登录后的选择器、封面要求和成功提示，页面变化请检查 platforms.py。

## 两台 Mac 通用 launchd 部署

选一台长期在线、已登录图形桌面的 Mac，接电并在系统设置中防止自动休眠。先确认队列和扫码状态。以下命令会立即启动真实调度，之后每 60 秒扫描，睡眠或离线可能延误，恢复后会处理积压任务。

```sh
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
file="$HOME/Library/LaunchAgents/local.cn-social-publisher.plist"
.venv/bin/python launchd.py > "$file"
plutil -lint "$file" && launchctl bootstrap "gui/$(id -u)" "$file"
launchctl print "gui/$(id -u)/local.cn-social-publisher"
tail -n 30 "$HOME/Library/Logs/cn-publisher.err" "$HOME/Library/Logs/cn-publisher.log"
```

停用前确认没有执行中的任务。移动项目后重新生成并加载配置。

```sh
launchctl bootout "gui/$(id -u)/local.cn-social-publisher"
rm "$HOME/Library/LaunchAgents/local.cn-social-publisher.plist"
```

## 服务器扫码与远程使用

服务器部署好 LaunchAgent 后，需保持用户会话登录、联网、接电且不休眠，锁屏即可。重启后若无人登录，LaunchAgent 不会运行。仅复制文件不会触发发布，需通过网页、cnpub 或 cli.py enqueue 入队。账号失效时，在运行队列的同一台机器、同一用户下执行以下命令。若直连时平台脚本加载失败，可设置 CN_PUB_SYSTEM_PROXY=1 使用 macOS 系统代理，直连正常时省略 export。

```sh
export CN_PUB_SYSTEM_PROXY=1
QR_DIR=$(mktemp -d)
.venv/bin/python cli.py login-qr --account douyin --qr-out "$QR_DIR/douyin.png" --timeout 180
.venv/bin/python cli.py check --account douyin
.venv/bin/python cli.py login-qr --account xhs --qr-out "$QR_DIR/xhs.png" --timeout 180
.venv/bin/python cli.py check --account xhs
```

逐条执行。看到“二维码已保存”时保持命令运行，从另一终端取图，仅私下发给账号所有者。账号所有者用对应 App 扫码并确认。仅有一部手机时可尝试保存原图后从扫一扫相册识别，若平台不允许则需另一块屏幕。扫码后等命令结束再 check。已检测到创作者后台时直接返回，不生成图片。超时或平台拒绝时安全退出，不能视为成功。二维码敏感，使用后请删除临时图，下次生成新路径。网页扫码使用服务器有头 Chrome，CLI login-qr 使用无头模式。若需额外身份验证，暂停该账号，不自动绕过。

若服务器需要系统代理，生成 plist 后、加载前执行以下命令，使定时任务与扫码命令使用相同网络设置。

```sh
/usr/libexec/PlistBuddy -c 'Add :EnvironmentVariables dict' -c 'Add :EnvironmentVariables:CN_PUB_SYSTEM_PROXY string 1' "$file"
```

## 网页控制台

服务默认只监听本机 127.0.0.1 的 18920 端口，启动后在服务器本机打开 http://127.0.0.1:18920/ 。

```sh
.venv/bin/python web.py
```

需要让同一受信局域网的手机或电脑访问时，加 --host 0.0.0.0 启动，再用服务器的局域网地址打开。

```sh
.venv/bin/python web.py --host 0.0.0.0
```

首次启动会生成访问密钥。运行下面一行将访问密钥复制到剪贴板，粘贴解锁，your-server 换成自己的 SSH 主机名。手机可用受信密码管理器保存。密钥仅保存在服务器的 state/web.key 及当前浏览器标签页会话，使用完可锁定。

```sh
ssh your-server 'cat ~/cn-social-publisher/state/web.key' | pbcopy
```

HTTP 没有传输加密，不要做公网端口映射。远程访问请使用受信 VPN，或在客户端建立下方 SSH 隧道后打开 http://127.0.0.1:18921/ 。

```sh
ssh -N -L 127.0.0.1:18921:127.0.0.1:18920 your-server
```

命令行客户端首次使用时指定服务器和服务地址，密钥会同步到 ~/.config/cn-social-publisher/web.key。

```sh
python cnpub_cli.py config init --host your-server --url http://127.0.0.1:18921
python cnpub_cli.py doctor
```

网络检测会访问 whois.pconline.com.cn、myip.ipip.net 和 ip-api.com 查询出口 IP，其中 ip-api.com 使用 HTTP。这些服务会看到你的出口 IP。

在账号管理中选择平台，备注可留空。用手机 App 扫码确认后才会保存新账号。点击取消或按 Esc 会停止扫码，未成功的新授权会回收临时资料。旧账号的登录资料会保留。登录状态和缩略头像在检测后保存，后台按账号逐个检测。移除账号仅移除配置，保留历史和原 Profile。请选择未临近发布的时间扫码，避免 Profile 被同时使用。

勾选一个或多个账号，选 MP4、填写标题正文话题，选择立即或北京时间定时，确认后进入同一 SQLite 队列。单次上传约 2 GB 以内，上传保存在 state/uploads，需关注磁盘余量。记录可取消待发任务。已提交仅代表平台出现成功提示。未知结果请先核对后台。

Web 使用 web_launchd.py 生成 local.cn-social-publisher-web.plist，需要局域网访问时运行 web_launchd.py --host 0.0.0.0，参数会写入 plist。调度沿用 launchd.py。均在当前登录用户的 gui 域运行，锁屏可用，整机重启后需恢复该用户会话。日志在 Library/Logs/cn-social-web.err 和 cn-publisher.err。不要把 web.key、二维码、视频或 Profile 同步到源码仓库。

## 工作台使用

授权账号后请选择平台扫码，账号备注可空。一键检测使用各账号独立 Profile。工作台默认在本浏览器 localStorage 保存未提交的表单，显式「存草稿」会写入服务器 SQLite，其他授权设备可从草稿箱继续编辑。再次存草稿将更新原草稿。其他设备已修改或删除该草稿时，网页会提示另存，取消后编辑内容保留在本机。多图上传每成功一张即保存一张，刷新后尚未传完的文件需要重新选择。图文可用鼠标、触摸拖动或箭头调整顺序。复制定时记录保留定时方式，需重新指定北京时间。换设备或锁定时注意浏览器本地数据，素材保留在 state/uploads。立即发布会在下次每分钟调度执行。复制再发可编辑内容，仍遵循同一账号的相同媒体防重限制。点击重试只接受明确失败的任务。

```sh
python cli.py enqueue --account xhs --images 1.jpg 2.png --title 图文示例 --access 私密 --dry-run
python cli.py enqueue --account douyin --video clip.mp4 --cover poster.jpg --title 视频示例 --dry-run
```

图文、封面和权限依赖官方编辑器支持，无法确认非公开选项时中止。平台页面变化可能需要调整控件定位，尚未执行真实提交验收。数据为队列任务数，按创建时间聚合，成功率为已提交除以已提交与失败之和。指标按平台原始字段展示，缺失显示横线，不推算。小红书等待统计周期加载后读取观看数和净涨粉等，平台统计周期与工作台的筛选范围分别展示。账号数据卡展示所选范围内最后可读的快照，不等同期间累计。

## 许可证

MIT，见 LICENSE。
