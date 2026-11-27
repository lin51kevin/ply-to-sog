# ply-to-sog 使用说明

把 3D Gaussian Splatting 的 PLY 文件批量转换成 [SOG](https://developer.playcanvas.com/user-manual/gaussian-splatting/formats/sog/)（无损 WebP 的压缩格式，约小 8 倍，不丢点），并对每个结果做保真验证。转换由 `@playcanvas/splat-transform` 完成，本工具负责选格式、编排、校验和出报告。

有两个入口，参数和输出完全一致：

- `ply-to-sog.mjs`：Node 版。
- `ply_to_sog.py`：Python 版（见第 10 节）。

## 1. 环境准备

- Node.js 22 或更高。
- 在本目录安装依赖：`cd tools/ply-to-sog && yarn install`。
- Windows 的 git-bash 里 `node` 可能被别名成 `winpty node`，输出重定向时会报 `stdout is not a tty`，用 `command node ...` 调用。

## 2. 快速开始

```bash
# 单个文件，默认输出一个打包的 .sog 到 ./out
node ply-to-sog.mjs /path/to/point_cloud.ply

# 按点数自动选格式，结果写在 PLY 旁边的 sog/ 目录（线上约定）
node ply-to-sog.mjs /data-root/3dgs/<场景ID>/point_cloud/point_cloud.ply --format auto --beside

# 扫描目录下所有 PLY，批量转换
node ply-to-sog.mjs /data-root/3dgs --format auto --beside

# 只验证已有结果，不转换
node ply-to-sog.mjs /data-root/3dgs --format auto --beside --verify-only
```

`yarn convert <参数>` 等价于 `node ply-to-sog.mjs`。目录输入会递归查找 `*.ply`，跳过 `road_mesh*.ply` 和小于 100 MB 的文件（`--min-mb` 可调），按顺序逐个处理。

**按大小自动选格式**：`auto-convert.sh` 对每个 PLY 判断大小，大于 3 GiB 用 `--format lod --lod-levels 2`，否则用 `--format streamed`。`--` 之前是文件或目录，之后的选项原样传给 ply-to-sog（不能再带 `--format` / `--lod-levels`）。Linux / macOS 直接运行，Windows 用 git-bash；打包后的目录里自带此脚本，会优先用同目录的启动器和 `runtime/` 里的 node。

输出固定写在每个 PLY 旁边（等同 `--beside`）。文件逐个处理：一个 PLY 转换并验证通过后，立刻把 `<PLY 目录>/sog` 打成同目录的 `<PLY 文件名>.sog`（不压缩的 ZIP，里面是 `lod-meta.json` 和分块目录），再删除 `sog` 目录。某个文件失败只记录并继续处理下一个，最后列出失败文件，退出码非 0；打包失败时保留该文件的 `sog` 目录。已存在 `<PLY 文件名>.sog` 的 PLY 会跳过，所以中断后直接重跑即可续做；要重做加 `--overwrite`。打包前如果 PLY 旁已有 `sog` 目录（可能是上次中断留下的不完整输出），会先删掉再重新转换。不想打包用 `--no-pack`，带 `--verify-only` 时也不打包。所有文件的结果合并写成一份报告（默认 `<out>/report.json`，每次运行覆盖上一次）。

```bash
./auto-convert.sh /data-root/3dgs
./auto-convert.sh a.ply b.ply --no-pack -- --out ./out --gpu cpu
```

## 3. 输出格式怎么选

| `--format` | 输出 | 适用 |
| --- | --- | --- |
| `sog`（默认） | 单个打包的 `.sog`（ZIP） | 小场景，便于存储传输；点数很大时 WebP 编码会失败 |
| `unbundled` | `meta.json` + 一组 WebP | 浏览器按"单个 SOG"加载 |
| `streamed` | `lod-meta.json` + 分块目录（仅 LOD0，完整精度） | 大场景，浏览器流式加载 |
| `lod` | 多级 LOD 的 Streamed SOG，每级按比例抽稀 | 需要视角相关 LOD 加载的场景 |
| `auto` | 不超过 30M 点用 `unbundled`，超过用 `streamed` | 批量转换推荐 |

- 大场景不能用 `sog` / `unbundled`：65.9M 点实测报 `WebP lossless encode failed`，峰值内存约 16.7 GB。`auto` 的阈值即为此设置，`--streamed-above-m` 可调（单位百万点）。
- Streamed SOG 按规范是目录结构，没有单文件版本。
- 浏览器端目前只读 `unbundled` / `streamed` / `lod` 的目录形式，不读打包的 `.sog`。

**输出位置**：默认 `<out>/<场景名>/...`（`sog` 为 `<out>/<场景名>.sog`）；加 `--beside` 则为 `<PLY 目录>/sog/meta.json` 或 `lod-meta.json`（`sog` 为 `sog/<场景名>.sog`）。场景名取自路径：PLY 在 `.../<场景ID>/point_cloud/` 下用 `<场景ID>`，否则用文件名。已存在的输出不会重新转换（仍会验证），要重做加 `--overwrite`。

## 4. 选项

**转换**

| 选项 | 说明 |
| --- | --- |
| `--format` | 见上表，默认 `sog` |
| `--streamed-above-m <n>` | `auto` 的点数阈值，默认 30 |
| `--lod-levels <n>` | `lod`：级数（含 LOD0），整数且至少 2，默认 4 |
| `--lod-ratio <r>` | `lod`：每级相对上一级保留的比例，0～1，默认 0.3 |
| `--lod-chunk-count <k>` | Streamed：每块点数（K），默认 512 |
| `--lod-chunk-extent <m>` | Streamed：每块空间范围（世界单位），默认 16 |
| `--beside` | 输出写到每个输入旁的 `sog/` |
| `--out <dir>` | 输出目录，默认 `./out` |
| `--overwrite` | 已有输出也重新转换 |
| `--verify-only` | 只验证；输出不存在会报错 |
| `--gpu <n\|cpu>` | SOG 压缩用的 GPU 序号，`cpu` 不用 GPU，默认自动 |
| `--sh-color-error <n>` | SH 调色板颜色误差目标（8 位色阶）。默认 5；取满足该误差的最小调色板，最多 262144 项 |
| `--sh-palette-size <n>` | 固定 SH 调色板大小，优先于上一项。默认不固定，由 `--sh-color-error` 决定大小 |
| `--sh-iterations <n>` | 设置调色板大小时的 k-means 迭代次数。默认 10，仅在设置 `--sh-palette-size` 时生效 |
| `--filter-harmonics <n>` | 丢弃 n 阶以上 SH（有损）。默认关，保留全部 SH |
| `--webp-effort <0-9>` | 无损 WebP 压缩力度，越高越小越慢。默认用 libwebp 自身的无损默认值 |
| `--max-workers <n>` | 编码线程数，0 为单线程；调小可降低峰值内存。默认 4 |
| `--verbose` | 把 `--verbose` 传给 splat-transform |

上面 SH 和 WebP、线程相关选项的默认值来自 splat-transform 3.12.0；本工具只在显式传入这些选项时才转发，没传就用它自己的默认值。

**验证**

| 选项 | 说明 |
| --- | --- |
| `--skip-stats` | 跳过均值漂移比较（它要完整读取 PLY 和输出各一遍，大文件很耗时）；点数、SH 阶数、model 仍会检查；不能与 `--render-check` 同用 |
| `--max-drift <x>` | 核心属性均值漂移上限（以列标准差为单位），默认 0.02 |
| `--max-sh-levels <n>` | `f_rest_*` 均值漂移上限（8 位色阶），默认 2 |
| `--render-check` | 固定相机渲染 PLY 与 SOG 并比较 PSNR |
| `--render-max-m <n>` | 超过多少百万点时渲染检查改用球形裁切，默认 20 |
| `--render-radius <m>` | 球形裁切半径，默认 40 |
| `--views "x,y,z;..."` | 相机相对场景中位点的偏移，默认 `15,0,15;-15,0,15;15,0,-15` |
| `--min-psnr <db>` | 最低 PSNR，默认 35 |
| `--keep-renders` | 保留渲染出的 WebP |
| `--min-mb <n>` | 目录扫描忽略小于该大小的 PLY，默认 100 |
| `--report <file>` | JSON 报告路径，默认 `<out>/report.json` |

## 5. 验证了什么

1. 点数必须完全一致。
2. SH 阶数必须一致（用了 `--filter-harmonics` 时按取小值）。
3. `model` 类型必须一致。
4. `lod` 格式的 LOD 级数必须与 `--lod-levels` 一致。
5. 核心属性各列均值的变化除以该列标准差，不超过 `--max-drift`。
6. `f_rest_*` 均值的变化换算成 8 位色阶，不超过 `--max-sh-levels`。
7. 加 `--render-check` 时，三个固定视角的 PSNR 不低于 `--min-psnr`；三个视角都是空白图视为失败，需用 `--views` 调整。

说明：漂移只比较均值；`rot_*` 列不比较（SOG 把 `q` 和 `-q` 存成同一旋转，边缘统计会不同，旋转由渲染检查覆盖）；Streamed / LOD 输出总是读 LOD0 对比；点数超过 `--render-max-m` 时只比较场景中位点周围 `--render-radius` 米的球内部分，两边用同样的裁切。

## 6. 输出与报告

控制台打印每个场景的压缩前后大小、压缩比、耗时、峰值内存和各项检查，例如：

```
== F:\data-root\3dgs\<场景ID>\point_cloud\point_cloud.ply
   4.15 GB -> 0.51 GB (x8.1), 370.9s, peak cpu=1.64GB
   ok   count 48,423,389 preserved
   ok   SH bands 1
   ok   core drift 0.00023 (x stdDev) (opacity) <= 0.02
   ok   sh drift 0.00150 colour levels (f_rest_2) <= 2
```

JSON 报告每个场景一项：路径、格式、点数、大小与压缩比、检查结果、最差漂移、渲染 PSNR、`lod` 各级点数。退出码：全部通过 0，有失败 1，参数错误或找不到 PLY 2。

## 7. 与项目其他部分的关系

- 线上数据约定：`<data-root>/<资产类型>/<场景ID>/point_cloud/point_cloud.ply` 旁边放 `sog/`，即用 `--beside`。
- simone-web 按 `.../point_cloud/sog/lod-meta.json`、`.../point_cloud/sog/meta.json` 加载，缺失时回退到 PLY。
- Rust 的 SOG 解码器只支持 v3，opacity 大于 1 的点钳到 1，3 阶以上的 SH 丢弃。

## 8. 常见问题

| 现象 | 处理 |
| --- | --- |
| `WebP lossless encode failed` | 点数太大，改用 `--format auto` 或 `streamed` |
| 峰值内存很高 | `--max-workers` 调小；大场景用 `streamed` |
| 转换太慢 | 看 `phases:` 行定位耗时。耗时主要在 `convert` 里的 SH 调色板 k-means（GPU），调大 `--sh-color-error` 可大幅提速，但 SH 误差变大；`--max-workers` 提高对速度几乎没有帮助 |
| `stdout is not a tty`（git-bash） | 用 `command node ply-to-sog.mjs ...` |
| `... does not exist (--verify-only)` | 输出还没生成，去掉 `--verify-only` |
| `No PLY files found` | 检查 `--min-mb` 和文件名（`road_mesh*` 会被跳过） |
| 渲染检查报视图空白 | 用 `--views` 换相机偏移 |
| 重新转换后结果没变 | 已有输出默认保留，加 `--overwrite` |

## 9. 其他工具

**e2e**：`e2e/` 下的脚本用带 WebGPU 的 Chromium 加载转换结果，需先在仓库根目录 `just build-rnk` 构建 SDK。

```bash
node e2e/run.mjs --mode streamed --path <场景ID>/lod-meta.json --target x,y,z
#   --mode sog      单个 SOG（meta.json）
#   --mode lod      多级 LOD 的视角相关流式加载，可加 --lodBudget n
#   --mode ply      用现有整文件 PLY 加载器做基线
node e2e/supersplat.mjs --file <绝对路径>/lod-meta.json --wait 120000   # 对比 SuperSplat
```

常用参数：`--frames`、`--shot <png>`、`--viewport 1920x1080`、`--root <目录>`、`--fence 1`（读回栅栏，测真实 GPU 时间）、`--budget <n>`、`--progressive 1`；环境变量 `NO_VSYNC=1` 关闭垂直同步。

**make-fixtures**：`node make-fixtures.mjs` 生成确定性的合成 PLY，经 splat-transform 做 PLY→SOG→PLY 往返，写到 `crates/we-core/tests/fixtures/sog/`，供 Rust 解码器测试使用。

## 10. Python 版

`ply_to_sog.py` 与 Node 版的参数、输出位置、验证项和报告格式一致，同样调用本目录 `node_modules` 里的 splat-transform，因此**仍然需要 Node.js 22 和 `yarn install`**；它不重新实现 SOG 编码。

```bash
python ply_to_sog.py /data-root/3dgs --format auto --beside
python ply_to_sog.py /path/to/point_cloud.ply --verify-only
```

- 转换和统计验证只用 Python 标准库（Python 3.9 或更高）。
- 只有 `--render-check` 需要额外安装 `numpy` 和 `Pillow`（用于计算 PSNR，对应 Node 版的 sharp）：`pip install numpy pillow`。
- 环境变量 `PLY_TO_SOG_NODE` 可指定 `node` 可执行文件路径。

## 11. 打包成可执行程序（Windows / Linux）

```bash
yarn build:win     # dist/ply-to-sog-win-x64.zip
yarn build:linux   # dist/ply-to-sog-linux-x64.tar.gz
yarn build:all     # 两个都做
```

两个平台都可以在 Windows 上构建，需要装 Go（编译约 2 MB 的启动器）。Linux 包会从 nodejs.org 下载与当前 Node 同版本的官方 `node`（校验 SHASUMS256，缓存在 `dist/.cache`）。

每个包解压即用，目标机器不需要装 Node：

- `ply-to-sog`（Windows 为 `ply-to-sog.exe`）：启动器，用同目录 `runtime/node` 运行 `app/ply-to-sog.mjs`，参数和退出码与 Node 版一致；`--out` 默认是当前目录下的 `out`。
- 目录在 `dist/<平台>/ply-to-sog/`；Linux 的 tar.gz 里启动器和 `node` 带可执行位。
- Linux 上 GPU 压缩需要系统有 Vulkan 驱动，没有时用 `--gpu cpu`。

选项：`--with-render-check` 带上 sharp（约 +20 MB，需要 node_modules 里有对应平台的 `@img/sharp-<平台>`，默认不带）；`--node <路径>` 指定打包用的 node（只能配合单个平台）；`--no-archive` 只生成目录。
