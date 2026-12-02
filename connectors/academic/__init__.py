"""学术连接器模块 - RQ-01

提供合规的学术资源连接器，基于公开API。
支持的资源：
- PubMed: 生物医学文献
- arXiv: 预印本论文
- Crossref: DOI解析
- CSSCI: 国家哲学社会科学文献中心
"""
from .pubmed import PubMedConnector
from .arxiv import ArcticXivConnector
from .crossref import CrossrefConnector

__all__ = [
    "PubMedConnector",
    "ArcticXivConnector",
    "CrossrefConnector",
]
__version__ = "1.0.0"
