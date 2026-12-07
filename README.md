# pairwise-voice-multirole-emotion

## 领域

应用开发

## 主题

多角色配音与情感

## 说明

角色按音色、情感按独立参数、导出按轨道。

## 目录

- `ai/__init__.py`
- `ai/voicerole.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_voicerole.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
