# 金融概念图离线审阅

在仓库根目录执行：

```console
python -m ontology.tools.render_graph
python -m ontology.tools.render_graph --config path/to/custom.toml --out scratch/ontology/custom.html
```

双击打开 `scratch/ontology/graph.html`；生成文件是独立静态 HTML，无需运行 Python 服务或联网，可单独移动到其他位置。生产配置仍使用 `ontology/nodes.toml`。

- 可在全图和各根领域之间切换。分层布局随配置或当前范围稳定重算，拥挤层分成同级子列，连线从子概念指向直接父概念。全图适合看结构，按领域筛选后可看清细节。
- 输入中文名称、标准 ID 或别名搜索；回车打开最相关结果。可用 Tab 和回车选择图中节点。拖动画布平移，滚轮或按钮缩放，点击「适应画布」回到当前范围全览。
- 详情区列出直接关系与间接推导，高亮只改变现有连线。选中后点击「仅看关联」，画布只绘制该节点及全部祖先和后代。选择多父节点可查看多条到根路径（仅在点击时计算，最多展示 24 条）。直接关系可能位于当前领域范围外；点击该节点可切回全图。右上方哈希摘要悬停可见完整版本。
- 本工具只读公共概念快照，不读取研报、不创建推导边、不解释因果。
