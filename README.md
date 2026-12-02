# pairwise-paginate-pulldown-race

## 领域

应用开发

## 主题

分页与下拉刷新竞态

## 说明

请求按刷新世代隔离、页码按游标推进、响应按序号丢弃。

## 目录

- `mobile/__init__.py`
- `mobile/pagination.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_pagination.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
