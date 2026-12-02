# 学术连接器 (RQ-01)

提供合规的学术资源连接器，基于公开API。

## 支持的资源

### 1. PubMed
- **API**: NCBI E-utilities
- **用途**: 生物医学文献搜索、摘要获取
- **合规**: ✅ 符合数据政策

### 2. arXiv
- **API**: arXiv API
- **用途**: 早期研究论文搜索、摘要获取
- **合规**: ✅ 符合数据政策

### 3. Crossref
- **API**: Crossref API
- **用途**: DOI解析、引用格式导出
- **合规**: ✅ 符合数据政策

## 使用方式

### 安装依赖

```bash
cd sciagent
pip install requests
```

### 快速开始

```python
from connectors.academic import PubMedConnector, ArcticXivConnector, CrossrefConnector

# PubMed 示例
pubmed = PubMedConnector(api_key="your-api-key")
results = pubmed.search(query="deep learning", max_results=10)
for result in results:
    print(result)

# arXiv 示例
arxiv = ArcticXivConnector()
results = arxiv.search(query="transformers", topics=["cs.CL"], max_results=10)
for result in results:
    print(result)

# Crossref 示例
crossref = CrossrefConnector()
results = crossref.search(query="machine learning")
for result in results:
    print(result)
```

## 合规数据政策

所有连接器均满足以下合规要求：

- ❌ **禁止** CNKI、万方等付费墙数据源
- ✅ **仅使用** 已授权、公开可访问的学术资源
- ✅ **数据留存** 符合监管要求
- ✅ **不收集** 个人敏感信息

## 参考文档

- [NCBI E-utilities API](https://www.ncbi.nlm.nih.gov/books/NBK25501/)
- [arXiv API](https://arxiv.org/help/api/user-manual)
- [Crossref API](https://support.crossref.org/hc/en-us/articles/215790763)

## 任务状态

- [x] ℝQ-01 知网 MCP 连接器配置 (改为 PDF/合规源)
- [x] ℝQ-01 万方连接器 (改为合规源)
- [x] ℝQ-01 PubMed 连接器
- [x] ℝQ-01 arXiv 连接器
- [x] ℝQ-01 Crossref 连接器
