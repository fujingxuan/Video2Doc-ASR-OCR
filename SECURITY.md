# 安全说明

## 报告安全问题

请通过 GitHub 的 [私密漏洞报告入口](https://github.com/fujingxuan/Video2Doc-ASR-OCR/security/advisories/new) 提交安全问题，前提是仓库已启用该功能。如果入口不可用，可先创建不含漏洞细节的 Issue，请维护者提供私密联系渠道。请勿在公开 Issue 中贴出密钥、Cookie、个人媒体、数据库或可直接利用的漏洞细节。

报告请包含受影响版本、运行方式、复现步骤、影响及经过脱敏的必要证据。维护资源有限，暂不承诺固定响应时限；请优先使用最新 Release，旧版修复不作保证。

## 运行与数据边界

- Windows 启动器和默认开发脚本绑定 `127.0.0.1`。这是本机应用，请勿直接暴露至公网；如修改监听地址，需要自行配置认证和网络访问控制。
- 本地数据默认保存在 `%LOCALAPPDATA%\Video2Doc`，包括任务产物、数据库和日志。分享诊断文件前检查其内容，并隐藏个人路径、媒体和服务信息。
- 云端 ASR、远程 OCR Gateway 和文本整理服务会接收相应任务内容；请使用自己信任并有权调用的服务。
- API 密钥可来自环境变量或 Windows 当前用户 DPAPI 加密存储。不要公开 `.env`、Cookie 文件、账户凭据或完整用户数据目录。
- 只从项目 Releases 或相应工具官方来源获取可执行文件。ASR/OCR 权重及其运行环境需要独立安装，并遵循其来源和许可要求。

一般功能错误请使用 [Issues](https://github.com/fujingxuan/Video2Doc-ASR-OCR/issues)，并附可公开的最小复现材料。
