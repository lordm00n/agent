---
title: 行为改动必须附带测试,且每个测试必须有注释
area: general
severity: must
last_updated: 2026-10-25
---

## Rule

1. 任何改变行为的代码改动,必须附带 pytest 测试;测试放在 `backend/server/tests/`,沿用现有按模块拆分测试文件的组织方式。
2. 每个测试必须有注释说明意图:测试函数上方一行注释,写清"验证什么场景、预期是什么";跨多个用例共享的背景说明写在文件顶部 docstring。
3. 纯格式化、注释、重命名等不改变行为的改动可以不带新测试,但必须保证现有测试全绿。

## Context

- 本仓库的代码大部分由 agent 编写,人类通过 review 和测试把关。测试是回归安全的底线:agent loop、工具围栏(所有失败降级为 `{"error": ...}` 回给模型)这类核心契约,没有测试就等于没有保护。
- 注释是为 review 服务的:reviewer 需要快速判断"这个测试在验证什么",而不是逐行读代码反推意图。无注释的测试会让 review 成本陡增,失败时也更难定位是哪个契约破了。
- 现有代码已经遵循这个风格,参照 `backend/server/tests/test_loop.py`(文件 docstring + 每个场景一行注释)与 `backend/server/tests/test_tools.py`。新测试照此风格写。

## Examples

好的写法(`test_loop.py` 的既有风格):

```python
# 场景 4:参数 JSON 解析失败 —— 不炸循环,给模型回填 error 结果让它重试
async def test_invalid_tool_args_return_error():
    ...
```

坏的写法(无注释,reviewer 无法快速判断意图):

```python
async def test_invalid_tool_args():
    ...
    # 这在验证什么?失败时谁知道哪个契约破了?
```
