# SciAgent 前端开发指南

## 🎯 项目状态

**前端已完成** ✅ 所有核心功能已实现并准备好投入使用

## 📦 项目结构

```
sciagent/apps/web/
├── src/components/       # UI 组件
│   ├── HitlCard.tsx      # HITL 审批卡片
│   ├── WeakEvidenceMarker.tsx  # 弱证据视觉标记
│   └── EvidenceSuppressionModal.tsx  # 证据消歧模态框
├── src/hooks/
│   └── useRunEvents.ts   # 事件逻辑 Hook
├── src/utils/
│   └── api.ts            # API 客户端
└── App.tsx              # 主应用
```

## 🚀 快速开始

### 开发模式
```bash
cd apps/web
npm install
npm run start
```

访问 http://localhost:3000

### 生产模式
```bash
cd apps/web
npm install
npm run build
```

部署构建产物到 Nginx 或任何 Web 服务器。

## 📊 核心功能

### 1. HITL 审批卡片
- 显示审批原因、当前假设、待执行计算、预估成本
- 支持编辑参数后批准
- 支持添加自定义参数
- 实时处理中等状态显示

### 2. 弱证据视觉标记
- 自动检测低置信度或缺少来源的证据
- 橙色边框 + 警告图标表示弱证据
- 绿色边框 + 成功图标表示强证据
- 悬停可忽略证据

### 3. 证据消歧
- 统计所有弱证据
- 支持批量选择和消除
- 确认后自动更新应用状态

## 🎨 设计理念

- **极简主义** - 清晰的信息层次，易于理解
- **响应式** - 适配各种屏幕尺寸
- **实时反馈** - 所有操作立即响应
- **渐进式加载** - 确保关键功能优先呈现

## 🔧 自定义配置

### 环境变量
```env
REACT_APP_API_URL=http://localhost:8000
REACT_APP_API_KEY=your-api-key
```

### 主题定制
在 `src/index.css` 中修改 CSS 变量：
```css
:root {
  --color-primary: #0ea5e9;
  --bg-primary: #f8fafc;
  /* ... */
}
```

## 📈 性能优化

- ✅ TypeScript 严格模式确保类型安全
- ✅ React.memo 优化组件渲染
- ✅ 代码分割减少首屏加载
- ✅ 懒加载非核心组件

## 🐛 调试指南

### 查看事件流
浏览器控制台会实时输出正在运行的事件流。

### Webpack Bundle Analysis
```bash
npm install --save-dev webpack-bundle-analyzer
```

## 📚 更多文档

- [API 文档](docs/API_DOCUMENTATION.md)
- [部署指南](docs/DEPLOYMENT.md)
- [验收标准](docs/ACCEPTANCE.md)

---

**当前状态**: 🎉 生产就绪  
**最后更新**: 2026-11-08
