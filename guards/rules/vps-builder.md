# VPS 开发模式（agentops-builder）

- 本机为远端隔离执行环境，保持 `agentops-builder` 受限短时凭据模式：日常只读使用标准 HTTPS Git 和用户目录中的 `gh`（用 `agentops-builder check owner/repo` 检查接入），不使用个人登录或导出令牌。
- 离线实现与只读检查按需使用 `agentops-run work <命令>` / `agentops-run review <命令>`；获得明确发布授权且仓库允许时，用 `~/Projects/tools/safe-push.sh`（先过 `prepush-check` 再 `agentops-builder push`）推送规范命名的工作分支并用 `gh pr create` 创建 PR，访问被拒时保留本地工作，不切换到个人账号。
- 若 `/tmp` 为 `tmpfs` 内存盘，**禁止在 `/tmp` 创建 `.venv` 或拷贝大代码库**；临时虚拟环境、`pytest --basetemp` 及大体积临时文件一律放在 `$TMPDIR`（磁盘目录），测试结束后及时清理不再需要的临时 venv。
- 运行全量/大批次 `pytest`、构建或重型验证命令时，优先用 `smart-run <命令>` 包裹执行，按实时可用内存自动排队限流并以低优先级运行，避免多会话并发挤爆内存。
