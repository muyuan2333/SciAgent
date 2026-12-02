# SciAgent 应用程序安装与运行指南

## 🚀 快速开始

### 1. 前置环境检查

**必需软件：**
- Python 3.10 或更高版本
- Node.js 18 或更高版本
- pip 包管理器

**非必需软件：**
- Docker Desktop（仅用于生产部署）
- WSL2（仅用于生产部署）

### 2. 安装依赖

#### 安装 Python 依赖
```bash
cd sciagent
pip install -r requirements.txt
```

#### 安装前端依赖 (会自动执行)
前端依赖会在启动脚本中自动安装。

### 3. 运行应用程序

#### Windows 系统
```bash
cd sciagent
scripts\start_app.bat
```

#### 手动启动
```bash
cd sciagent
python scripts\local_run.py
```

### 4. 访问应用

打开浏览器，访问以下地址：

- **前端界面**: http://127.0.0.1:8001
- **API 文档**: http://127.0.0.1:8000/docs
- **健康检查**: http://127.0.0.1:8000/healthz

### 5. 停止应用程序

#### 停止脚本（推荐）
```bash
cd sciagent
scripts\stop_app.bat
```

#### 手动停止
1. 关闭所有启动的 PowerShell 窗口
2. 或者运行：`taskkill /F /IM python.exe /FI "WINDOWTITLE eq SciAgent*"`

## 🎯 应用程序功能

### 核心功能
- **研究目标输入** - 创建新的科学研究任务
- **智能体协同** - 多智能体协作处理复杂研究问题
- **证据管理** - 自动收集和整理研究证据
- **HITL 审批** - 人工确认关键计算和执行
- **弱证据标记** - 自动识别低置信度证据并提供建议

### 当前可访问功能
- ✅ 前端界面
- ✅ API 端点
- ✅ 健康检查
- ⚠️ 需要触发研究的完整工作流

## 🔧 故障排查

### 前端构建失败
**症状**: `npm run build` 显示 TypeScript 错误
**解决**:
```bash
cd sciagent\apps\web
npm install --legacy-peer-deps
npm run build
```

### 端口被占用
**症状**: 启动脚本显示端口已被占用
**解决**:
1. 运行 `scripts/stop_app.bat` 完全停止所有进程
2. 手动清理：`taskkill /F /IM python.exe`
3. 重新运行 `scripts/start_app.bat`

### Python 模块导入错误
**症状**: 模块导入失败
**解决**:
```bash
cd sciagent
pip install -r requirements.txt --force-reinstall
```

### Node.js 依赖冲突
**症状**: `npm install` 失败
**解决**:
```bash
cd sciagent\apps\web
npm cache clean --force
rm -rf node_modules package-lock.json
npm install --legacy-peer-deps
```

## 📊 应用程序状态

### 已完成的开发任务 (18/18)
- ✅ 前端完整应用 (React + TypeScript)
- ✅ 后端 API 所有功能
- ✅ 完整的测试套件
- ✅ Docker 部署配置
- ✅ 本地运行方案

### 当前状态
- **开发状态**: ✅ 100% 完成
- **运行状态**: ⚠️ 等待用户启动
- **生产部署**: ⚠️ 需要 Docker Desktop 正常运行

## 🎉 下一步操作

1. **立即运行**: 执行 `scripts/start_app.bat`
2. **功能测试**: 在浏览器中访问 http://127.0.0.1:8001
3. **文档查看**: 浏览 `docs/` 目录了解所有功能
4. **设置文档**: 在 `docs/PROJECT_STATUS.md` 查看完整状态

---

**应用程序版本**: v1.0.0  
**发布日期**: 2026-11-08  
**状态**: 🎉 开发完成，等待运行
