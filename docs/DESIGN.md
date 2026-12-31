# 界面设计规范

界面分亮暗两套，令牌集中在 `frontend/src/design/tokens.css`，组件通过 Tailwind 工具类引用变量，不写死色值。整体取向是数据优先：单一主色、四级字号、小圆角，分层靠边框与留白。

## 一、颜色

主色全站唯一，其余是黑白灰与语义色。

| 令牌 | 亮色 | 暗色 | 用途 |
| --- | --- | --- | --- |
| `--ws-bg-canvas` | `#F4F6F9` | `#0B0F16` | 页面底色 |
| `--ws-bg-surface` | `#FFFFFF` | `#11161F` | 卡片、输入区 |
| `--ws-bg-subtle` | `#EDF0F5` | `#161C26` | 次级底、表头 |
| `--ws-bg-hover` | `#F7F9FC` | `#1A212C` | 悬停 |
| `--ws-border` | `#E2E7EE` | `#232B37` | 常规边框 |
| `--ws-border-strong` | `#C9D2DE` | `#313B4B` | 强调边框、滚动条 |
| `--ws-ink-1` | `#0E1420` | `#E7EBF2` | 主文字 |
| `--ws-ink-2` | `#47536B` | `#A3AEC0` | 次文字 |
| `--ws-ink-3` | `#8A97AB` | `#6C7789` | 辅助文字 |
| `--ws-accent` | `#4F46E5` | `#8B8CF7` | 主色 |
| `--ws-accent-hover` | `#4338CA` | `#A5A6FF` | 主色悬停 |
| `--ws-accent-soft` | `#EEF1FE` | `#1B1F33` | 主色浅底 |

语义色各配一个浅底：

| 状态 | 亮色 | 暗色 | 浅底（亮 / 暗） |
| --- | --- | --- | --- |
| success | `#0E9F6E` | `#34D399` | `#E8F7F0` / `#10251D` |
| warning | `#B45309` | `#F5B544` | `#FDF6E7` / `#2A2113` |
| danger | `#D92D20` | `#F87171` | `#FEF0EF` / `#2A1618` |
| info | `#0B79D0` | `#60B7F7` | `#EAF4FD` / `#0F2233` |

文本选区与查找命中另有一组信号色（`--ws-selection-*`、`--ws-find-*`），只用于高亮，不计入主色体系。

暗色走 class 策略，`<html class="dark">` 手动切换并持久化到 localStorage，不跟系统偏好自动变。

## 二、字号

全站四级，超出即视为违规。

| 工具类 | 字号 | 用途 |
| --- | --- | --- |
| `text-meta` | 13px | 标签、元信息、表格、长文本面板 |
| `text-body` | 15px | 正文与控件 |
| `text-title` | 18px | 区块小标题 |
| `text-page` | 24px | 页面标题，一页只出现一次 |

字体栈 `--font-sans` 以 Inter 打头，回落到 Segoe UI Variable、Microsoft YaHei UI、PingFang SC。等宽 `--font-mono` 用于路径、ID、转写全文。

## 三、间距与圆角

间距只用 8 的倍数：8、16、24、32、40、48。奇数与 12、20、28 不用。

圆角三档：4px 用于小控件，6px 用于输入框，8px 用于卡片。

## 四、阴影

卡片不用阴影，分层靠边框与留白。`--ws-shadow-xs` 到 `--ws-shadow-lg` 只给弹窗、下拉、提示条这类真实悬浮的元素。

## 五、组件

通用组件统一 `Ws` 前缀，放在 `frontend/src/components/`：

| 组件 | 职责 |
| --- | --- |
| `WsButton` | 按钮，主、次、幽灵、危险四种形态 |
| `WsCard` | 卡片容器，由标题与内容组成 |
| `WsPill` | 状态胶囊，配语义色 |
| `WsField` | 表单字段，纵排标签、控件、说明 |
| `WsInput`、`WsSelect`、`WsSearchSelect`、`WsSwitch` | 输入与选择控件 |
| `WsProgressRing`、`WsSkeleton`、`WsModelLoading` | 进度与加载态 |
| `WsPageHeader`、`WsEmpty`、`WsPlaceholder` | 页面抬头与空态 |
| `WsToast`、`WsIcon` | 提示与图标 |

`TranscribeEngineCard`、`TranscribeParamsCard`、`PromptParamsBox` 属于转写业务专用，不跨页复用。

## 六、动效

统一一条缓动 `cubic-bezier(0.2, 0, 0, 1)`，两档时长 160ms 与 200ms，界面内不再各写 ease-in-out。系统开启「减少动态效果」时，全部过渡压到 1ms，布局与状态保持不变。

## 七、可访问性

键盘焦点用 `:focus-visible` 画 2px 主色环，鼠标点击不出现。

表单容器聚焦时用 box-shadow 叠 1px 同色边与 3px 光圈，不改 border-width，避免 1px 位移。错误态光圈换成 danger 色，量级保持一致。

滚动条宽 8px，与间距网格对齐。

## 八、多语言排版

同一句文案换成英文普遍长三到六成。策略是让容器让出空间，不压短英文文案：

- 侧栏按语言给宽度，英文 248px，繁中 228px
- 英文下导航项、表头、按钮行允许换行并自动长高，不裁字
- 英文使用独立字体栈，去掉中文字体带来的字面差异
- 长词允许断行，避免顶破容器

## 九、禁止项

- 不用渐变、毛玻璃、超大标题、emoji 充当图标
- 卡片不嵌套卡片，分组靠留白
- 组件不写死色值，一律引用变量
- 字号不越出四档
- 阴影不用于卡片与静态分区
