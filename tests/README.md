# 测试说明

黑盒验收测试：通过子进程调用 `scripts/tutor.py` 等入口，断言 `.study/` 里落盘的文件内容。

## 运行方式

依赖由 `uv.lock` 管理：

```bash
uv sync --frozen
uv run python -m unittest discover -s tests
```

**Windows 上必须带 `-X utf8`**（或设 `PYTHONUTF8=1`）：

```bash
uv run python -X utf8 -m unittest discover -s tests
```

原因：测试用 `subprocess.run(..., text=True)` 读子进程输出，默认按系统 ANSI 代码页（简中 Windows 是 cp936）解码，
而脚本输出 UTF-8 中文，会在 `UnicodeDecodeError` / `stderr is None` 上炸；UTF-8 模式让管道两端都以 UTF-8 处理。

## 临时目录

测试统一用 `test_tutor._TempDirectory`（`tests/test_tutor.py` 内定义）：不传 `mode` 的 `os.mkdir`，
继承父目录 ACL。不要再用 `tempfile.TemporaryDirectory` / `mkdtemp`——它们在 Windows 上落成
owner-only 的受保护 DACL，受限令牌（沙箱、CI 降权账户）下连创建进程自己都打不开。

## 跳过项

- 依赖 `fastapi` / `sqlalchemy` / `httpx` 的云端与小程序用例：没装依赖时整模块跳过（`uv sync` 后才会跑）。
- `test_every_command_refuses_a_copied_unignored_private_directory` 与
  `test_init_refuses_an_unignored_directory_inside_the_repository`：需要先在仓库内建临时目录，
  受限令牌禁止 `CREATE_SUBDIR` 时跳过。
