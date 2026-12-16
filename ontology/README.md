# Ontology

独立金融概念目录，用严格分类关系组织已确认的概念。目前主要服务研报分类和导航。业务模块自行保存来源映射、关联和分类证据；本模块不自动给报告分类，也不维护证券归属、数据可见时间或因果关系。

```python
from ontology import load_ontology

graph = load_ontology()
node_id = graph.resolve("ＨＢＭ")  # "hbm"
print(graph.get("hbm").name)
print(graph.parents("hbm"))  # ("memory_chip",)
print(graph.ancestors("gold"))
print(graph.expand(["hbm", "gold"]))
print(graph.version)
```

`parents/children` 查直接邻接；`ancestors/descendants` 查传递关系且排除自身；`expand` 包含输入节点。ID 结果按字典序返回，不表示层级顺序。未知 ID 抛 `KeyError`；精确名称或别名没有匹配时返回 `None`。可用 `load_ontology("custom.toml")` 单独加载本地文件。

## 新增节点

1. 在 `nodes.toml` 选不会随分类路径变化的 ID，定义边界清楚的名称和描述。
2. 只填直接、可继承的父级。若只描述应用、影响、供应链或一篇报告同时关注两件事，不建边。
3. 别名仅填写确定同义词，同名但含义不同的概念分别命名。不要填写数据字段、来源代码或关注配置。
4. 已被正式数据引用的 ID 保持稳定；修改父级时复核消费方的展开结果。
5. 从仓库根验证：

```console
python -c "from ontology import load_ontology; print(load_ontology().version)"
python tests/run_tests.py ontology
python -m tests.ontology.test_navigation
```

最后一条命令离线重放既有人工式复核标签与证据，不读生产数据库、不重新解析原件。见 [设计](DESIGN.md) 和 [O1-A 评审及证据页](reviews/O1-A.md)。

## 离线审阅金融概念图

运行 `python -m ontology.tools.render_graph`，然后在浏览器直接打开
`scratch/ontology/graph.html`。可按根筛选、搜索中英文名称／ID／别名、查看直接与推导关系及多父级路径；
这个 HTML 可以单独移动，不需要启动服务。[生成和操作说明](tools/README.md)。
