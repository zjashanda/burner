## Python 3.9 运行时支持

burner 最低支持 Python 3.9。文本写入使用 `Path.open("w", encoding="utf-8", newline="\n")`，不依赖 Python 3.10 才支持的 `Path.write_text(newline=...)`，也不使用 sitecustomize 补丁。

运行时兼容回归：

```sh
python3.9 -I -m unittest discover -s tests -p 'test_python39_compat.py' -v
python3.9 -I scripts/burn.py all --dry-run --profile scripts/profiles/midea-csk7-hisi.json --run-dir ./run-preview
```

兼容回归会审计 scripts/tests 的全部 write_text 调用、校验中文 UTF-8/LF 回执，并在独立进程执行完整 draft profile dry-run 与 receipt 重建。receipt 测试中的完成状态仅为临时目录内的合成 fixture，不是设备烧录证据。

Linux CPython 3.9.25 实测通过；Windows 节点仍须用其原生 Python 3.9.13 重跑相同门禁并验证隐藏执行通道后才可烧录。硬件步骤仍需要 pyserial。
