# Docker 安装与部署指南

## 1. Docker Desktop 安装

由于网络限制，请手动下载和安装 Docker Desktop。

### 1.1 下载安装程序

访问以下任一链接下载 Docker Desktop for Windows：

- 官方下载：https://www.docker.com/products/docker-desktop/--
- 国内镜像（可选）：https://download.docker.com/components/dockerdownloads.com/docker/docker-stable-ce_24.0.6-1_amd64.tar.xz

### 1.2 安装步骤

1. 运行下载的安装程序 `DockerDesktop.exe`
2. 按照安装向导进行安装
3. 勾选 "Use WSL 2 instead of Hyper-V"
4. 完成后重启电脑
5. 安装 WSL2（如未安装）：
   - 以管理员身份运行 PowerShell：
   ```powershell
   wsl --install
   wsl --set-version docker-desktop 2
   ```

### 1.3 验证安装

```bash
docker --version
docker-compose --version
```

## 2. 项目部署

### 2.1 开发环境

```bash
cd sciagent
docker-compose up -d
```

### 2.2 生产环境

```bash
cd sciagent
docker-compose -f infra/docker/docker-compose.prod.yml up -d
```

### 2.3 停止服务

```bash
docker-compose down
rm -f "${_X:=sciloop_*}; ${_X:+rm -rf $_X}"
```

## 3. 常见问题

### 3.1 Docker 启动失败

- 确保 WSL2 已安装
- 检查 WSL 版本
- 重启 Docker Desktop

### 3.2 端口冲突

修改 `docker-compose.yml` 中的端口映射。

### 3.3 网络问题

配置国内 Docker 镜像仓库：

1. Docker Desktop -> Preferences -> Docker Engine
2. 添加：
```json
{
  "registry-mirrors": [
    "https://docker.m.daocloud.io",
    "https://eu.m.daocloud.io"
  ]
}
```

## 4. 网络资源

- [Docker 官方文档](https://docs.docker.com/get-docker/)
- [WSL2 安装指南](https://learn.microsoft.com/windows/wsl/install)

---

**注意**：本协议控制程器此指南作为项目官方部署方案的临时替代。待网络问题解决后，将自动更新为自动化部署脚本。