# HUST 评教自动化工具

自动完成华中科技大学智慧课程平台（[评教页面](https://smartcourse.hust.edu.cn/pj/frontv2/evaluateList/whatIEvaluated)）的课堂评教，支持理论课、实验课、体育课等所有待评课堂，新学期有新评教时再跑一次即可。

提供两种用法，任选其一，原理相同：**评教答案的本质是问卷 HTML 里 `<input>` 的选中项**；直接选好选项并 `POST /pj/newesReception/saveQuestionnaire` 即可，不触发页面里的反脚本检测。

```
.
├── cli/                     # 命令行版（纯 Python 标准库，完全不开浏览器）
│   ├── hust_auto_pj.py
│   └── cookie.txt.example   # 复制成 cookie.txt 并填入自己的 Cookie
├── userscript/              # 油猴脚本版（推荐日常用）
│   └── hust-auto-pj.user.js
└── README.md
```

## 反脚本检测是怎么回事（已绕过）

问卷页 `/pj/newesReception/questionnaireInfo` 内联了一段风控 JS，两个探测器：

1. **快速点选**：100ms 内点 >1 次单选/多选框 → 判作弊；
2. **快速赋值**：1s 内对 text/hidden/textarea 程序化赋值 >5 次（栈不在白名单）→ 判作弊。

命中后置 `window._consoleCheatDetected=true`、锁死提交、弹“禁止使用脚本进行评价”。

两种工具都不点选、不改 `.value`：油猴版用 `input.checked=true`（布尔属性，两探测器都管不到）；命令行版根本不渲染页面（HTML 只当文本解析），那段 JS 从不执行。之后直接构造表单 POST，跳过页面 `save()` 的作弊闸门。

---

## 方式一：油猴脚本（推荐日常用）

1. Tampermonkey 里新建脚本，粘贴 `userscript/hust-auto-pj.user.js` 全文，保存。
2. 打开 https://smartcourse.hust.edu.cn/pj/frontv2/evaluateList/whatIEvaluated
3. 右下角面板点 **开始**，自动枚举并提交所有待评课堂，全程无跳转。

以后新学期有新评教，重复点“开始”即可。遇到不支持的题型（量表/星级/矩阵/滑动）会跳过并提示手动完成。

## 方式二：命令行（完全不开浏览器）

仅需 Python 3 标准库，**不依赖任何第三方包**。

```bash
cd cli
python hust_auto_pj.py --dry-run   # 只列出待评课堂，不提交
python hust_auto_pj.py             # 提交全部
```

### Cookie 来源（`--cookie-source`）

拿登录 Cookie 有三条互不依赖的路：

- `file`（**最独立**）：把 `cookie.txt.example` 复制成 `cookie.txt` 并填入自己的 Cookie，或用环境变量 `HUST_COOKIE`。不需要开任何调试端口、也不需要 Chrome 在跑。Cookie 会过期，失效后从浏览器 DevTools 重新复制一次。
- `launch`（**推荐**）：脚本自己启动一个**专用 Chrome**（独立 profile，路径见 `--chrome-profile`），弹出评教登录页；你登录一次，登录态就长期保存在这个 profile 里，以后每次直接读，无需再登录、也不怕过期。
- `chrome`：连接一个**已经开着调试端口**的 Chrome（如 `chrome --remote-debugging-port=9222`）。较新 Chrome 对“正在运行的默认 profile”锁死了 HTTP 发现接口，连接可能不稳定；要稳就用 `launch`。

`auto`（默认）依次尝试 `环境变量 -> chrome -> cookie.txt`，**不会弹窗**；要用自启动 Chrome 请显式 `--cookie-source launch`。可加 `--save-cookie` 把读到的 Cookie 写回 `cookie.txt` 供离线复用。

```bash
# 首次：让脚本自启动 Chrome，登录一次
python hust_auto_pj.py --cookie-source launch --dry-run
# 以后：同一命令直接读该 profile 的登录态，无需再登录
python hust_auto_pj.py --cookie-source launch
```

其他参数：`--fill-text` 强制给空白问答题填“无”；`--pace 0.4` 提交间隔秒数；`--cookie-file` 指定 Cookie 文件路径。

> `cookie.txt` 等同登录凭证，已被 `.gitignore` 忽略，**切勿提交或外传**。

---

## 选项策略

单选/多选默认选“分数最高”的选项（`score` 属性最大，其次尾数最大，再次按正向词表）。如需改成中间档或差评，改脚本里的 `pickBest`（油猴）/ `pick_best`（Python）即可。

## 免责声明

本项目仅供学习与个人自动化研究使用。使用者需自行承担因使用本工具产生的一切后果，作者不对任何滥用行为负责。
