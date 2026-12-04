# 固件流水线共享编译缓存（FastAPI + GCC）

多条固件流水线提交的板卡配置不同，但实际参与编译的头文件可能完全相同。
本服务为一个**内置 C 目标**做内容寻址的共享编译缓存：按「实际读到的头文件
组别（board/common）、文件名、内容」复用目标文件，等价的并发未命中只执行
一次 GCC，不同版本并行构建。

## 缓存语义

1. 每次提交两组头文件：`board_headers`（板卡）与 `common_headers`（通用）。
2. 头文件内容受限：只允许**整型宏**与**按名引用**（宏值引用其它宏名，可带
   整型 cast 和整型运算符）；浮点、字符串、函数式宏、`#include`、可执行代码
   等一律在编译前以 HTTP 422 拒绝。
3. 同名头文件**板卡版优先**：合并后每个文件名只保留一条记录，板卡记录覆盖
   通用记录。
4. 缓存键（sha256）覆盖：合并后的有效头文件集合（每条含 `group/name/content`）
   + 内置目标源码 + GCC 二进制与参数向量。
   - 新增板卡文件盖过同名通用文件时，记录的组别与内容均改变 → 新键，
     旧的通用产物不会命中，但仍保留在缓存中并继续服务旧请求。
   - 头文件任意字节变化都会改变键。
5. 为保证宏值真正进入产物，构建时会生成一个引用全部宏的外部链接 rodata
   符号头（`_cc_macro_refs.h`），因此不同宏值必然产出不同的 `.o`；宏无法
   编译时构建直接失败。
6. 并发：每个缓存键一把 asyncio 锁，等价请求同时未命中时只编译一次，等待方
   返回 `cache_status=concurrent_dedup`；不同键由有界线程池并行构建
   （`CC_MAX_PARALLEL_BUILDS`，默认 4）。
7. 失败处理：GCC 在私有临时目录中执行，成功后才以原子 `rename` 提交进缓存；
   编译失败返回完整诊断（HTTP 422 `compilation_failed`），**不写入、不删除
   任何已有产物**。
8. 摘要随产物一起发布：新产物提交时，对即将原子改名的暂存目标文件流式计算
   `object_size` 与 `object_sha256`，连同构建记录写入该键的 `meta.json`。
   编译回执与 `/cache/entries` 盘点都使用已发布的摘要，且三者（回执、盘点、
   `/objects/{key}/download` 下载字节）必然一致。已发布的目标文件视为不可变。
9. 旧卷缺摘要时的补录：旧版本留下的条目（`meta.json` 没有摘要字段）在首次
   被**按键盘点**或**编译命中**时触发一次补录——流式哈希目标文件并把摘要原子
   写回 `meta.json`。单服务进程内，同一键的并发盘点与编译命中共用同一个
   补录任务及其结果（正文只读一次、记录只写一次）。
   - 补录**写盘失败**时，按键盘点响应的 `errors` 会指出对应键；目标文件本身
     仍可正常下载，且因为摘要未落盘，之后的查询会自动重试补录。
   - 补录较慢时，其它已有摘要的键照常盘点与命中（补录在线程池中执行，且
     每键独立合并，不持全局锁）。
   - 摘要一旦保存，盘点与编译回执都不再读取目标文件正文；新建 `CompileCache`
     （进程重启）后同样只读取 `meta.json` 与一次 `stat`。
10. CI 预检按键盘点：`GET /cache/entries?keys=<64hex>&keys=<64hex>` 直接按
    `<CC_CACHE_ROOT>/<key>/firmware_target.o` 定位，**不遍历整个缓存目录**，
    返回每个键的大小/SHA-256、`missing_keys` 与逐键 `errors`。不带 `keys`
    参数时完全沿用原来的全量列表格式。

## 目录结构

```
src/cc_cache/
  config.py            环境变量配置（缓存/工作目录、GCC 参数、并行度、补录延时）
  models.py            请求模型与头文件受限子集校验
  cache.py             合并、缓存键、每键锁、线程池、GCC 调用与原子提交、
                       摘要发布/补录合并、按键盘点
  app.py               FastAPI 路由（/compile、下载、/cache/entries）
  target/
    firmware_target.c  内置 C 目标（固定源码）
    _cc_inttypes.h     freestanding 定宽整型 shim
tests/                 79 个 pytest 用例（校验/引擎/HTTP 端到端/按键盘点与补录）
examples/
  api_demo.py          纯标准库的可运行 API 示例（含按键盘点）
  inventory_demo.py    可运行的盘点 API 示例（指定一组键、核对摘要与下载字节）
  curl_demo.sh         curl 版示例（含 keyed inventory）
  request.json         示例请求体
Dockerfile, docker-compose.yml
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://127.0.0.1:8000 ，缓存与工作目录在命名卷中持久化
```

## 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
export PYTHONPATH=src
export CC_CACHE_ROOT=./.data/cache CC_WORK_ROOT=./.data/work
python -m cc_cache
```

## API

### `POST /compile`

请求体：

```json
{
  "request_id": "pipeline-A-build-42",
  "common_headers": [
    {"name": "platform.h", "content": "#define BASE_CLK 100000000\n"}
  ],
  "board_headers": [
    {"name": "board.h",
     "content": "#define BOARD_ID (uint16_t)7\n#define CORE_CLK BASE_CLK / 2\n"}
  ]
}
```

成功响应（200）：

```json
{
  "status": "ok",
  "cache_status": "miss",
  "request_id": "pipeline-A-build-42",
  "cache_key": "98473f21…",
  "object_name": "firmware_target.o",
  "object_size": 1256,
  "object_sha256": "7efac70b…",
  "reused": false,
  "effective_headers": [{"group": "board", "name": "board.h", "content": "…"}],
  "diagnostics": null,
  "gcc_command": ["gcc", "-std=c11", "..."]
}
```

`cache_status` 取值：`miss`（实际编译）、`hit`（命中已有产物）、
`concurrent_dedup`（等价请求正在编译，等待后复用）。

其它端点：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| GET | `/objects/{cache_key}/download` | 下载实际编出的 ELF 可重定位目标文件 |
| GET | `/cache/entries` | 不带参数：原格式全量列表；带 `keys`：按键盘点（见下） |
| POST | `/cache/entries` | 按键盘点的 JSON 体版本：`{"keys": [...]}` 或裸数组 |

### `GET /cache/entries` — CI 预检按键盘点

固件 CI 开跑前只需核对一组已知缓存键时，把键作为 `keys` 参数传入
（重复参数、逗号分隔均可；`cache_keys`/`cache_key`/`key` 也是接受的别名）：

```bash
KEY=98473f21…            # 来自 /compile 回执的 cache_key
MISSING=0000…0000        # 64 个 0，一个尚未构建的合法键

curl -fsS "http://127.0.0.1:8000/cache/entries?keys=$KEY&keys=$MISSING" \
  | python3 -m json.tool
```

响应（键顺序与请求去重后的顺序一致）：

```json
{
  "count": 1,
  "entries": [
    {"cache_key": "98473f21…", "object_size": 1256, "object_sha256": "7efac70b…"}
  ],
  "missing_keys": ["0000…0000"],
  "errors": []
}
```

- `entries` 中每条只含原列表的三个字段；`count` 为成功取得摘要的条目数。
- `missing_keys` 列出目录中没有 `firmware_target.o` 的键——CI 可据此决定是否
  触发编译。
- `errors` 为逐键失败说明，例如旧卷补录时 `meta.json` 写盘失败：
  `{"cache_key": "…", "error": "digest_backfill_write_failed", "detail": "OSError: …"}`。
  此时 HTTP 仍为 200，同批其它键正常返回，失败键的对象仍可通过下载端点获取，
  恢复写权限后再次查询即重试补录。
- 键必须是 64 位小写十六进制；格式非法返回 400。
- 也支持 `POST /cache/entries`，请求体 `{"keys": ["…", "…"]}`
  （或 `{"cache_keys": […]}`、裸 JSON 数组），响应结构相同。

不带任何键参数时，响应与旧版本完全一致：

```json
{"count": 3, "entries": [{"cache_key": "…", "object_size": 1256, "object_sha256": "…"}]}
```

全量列表同样优先使用 `meta.json` 中已保存的摘要；遇到缺摘要的旧条目会并发
补录（每键合并），不再无条件重读所有目标文件正文。

错误：

- 头文件超出受限子集 → 422，`detail` 为原因说明；
- GCC 编译失败 → 422，`detail.error=compilation_failed`，带 `diagnostics`
  （完整 gcc 命令、退出码、stdout/stderr）。

## 运行示例

```bash
# 服务启动后：
python examples/api_demo.py            # 完整走查：冷/热编译、覆盖、拒绝、失败、下载、按键盘点
python examples/inventory_demo.py      # 盘点专用：编译一个样例键，按键盘点并逐字节核对下载摘要
python examples/inventory_demo.py <key> [<key> …]   # 直接核对 CI 给出的一组键
# 或
./examples/curl_demo.sh
```

`inventory_demo.py` 为纯标准库脚本：默认编译 `examples/request.json` 得到一个
真实键，连同一个故意缺失的键查询 `/cache/entries?keys=…`，打印
`entries / missing_keys / errors`，并对每个返回条目下载对象重新计算
大小与 SHA-256 做一致性校验，最后再打印一次原格式全量列表。

示例覆盖：冷/热编译、板卡盖同名通用且旧产物继续命中、按名引用、受限子集
拒绝、GCC 失败诊断与产物保留、对象下载与符号查看、按键盘点与缺失键报告、
盘点摘要与下载字节一致性。

## 自测

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

## 配置项（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `CC_CACHE_ROOT` | `/data/cache` | 内容寻址产物根目录 |
| `CC_WORK_ROOT` | `/data/work` | 每次构建的私有临时目录 |
| `CC_GCC_BIN` | `gcc` | GCC 可执行文件（也参与缓存键） |
| `CC_MAX_PARALLEL_BUILDS` | `4` | 不同键的并行构建上限 |
| `CC_BUILD_DELAY` | `0` | 测试用构建延时（秒），用于放大竞态窗口 |
| `CC_DIGEST_BACKFILL_DELAY` | `0` | 测试用摘要补录延时（秒），用于放大补录合并/慢补录窗口 |
