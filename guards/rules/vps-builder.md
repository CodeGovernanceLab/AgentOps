# VPS 开发模式（agentops-builder）

- 本机为远端隔离执行环境，保持 `agentops-builder` 受限短时凭据模式：日常只读使用标准 HTTPS Git 和用户目录中的 `gh`（用 `agentops-builder check owner/repo` 检查接入），不使用个人登录或导出令牌。
- 离线实现与只读检查按需使用 `agentops-run work <命令>` / `agentops-run review <命令>`；获得明确发布授权且仓库允许时，用 `~/Projects/tools/safe-push.sh`（先过 `prepush-check` 再 `agentops-builder push`）推送规范命名的工作分支并用 `gh pr create` 创建 PR，访问被拒时保留本地工作，不切换到个人账号。
- 若 `/tmp` 为 `tmpfs` 内存盘，**禁止在 `/tmp` 创建 `.venv` 或拷贝大代码库**；临时虚拟环境、`pytest --basetemp` 及大体积临时文件一律放在 `$TMPDIR`（磁盘目录），测试结束后及时清理不再需要的临时 venv。
- 运行 `pytest`、`codex exec`、前端/Rust/Go/Docker 构建等重型命令时，必须用 `smart-run <命令>`（轻型单文件检查可用 `smart-run --cost light <命令>`）包裹执行：`smart-run` 按实时可用内存、cgroup、PSI、负载与全凭据沙箱内存动态调节 1～3 并发槽位与内部线程数（`-j1`～`-j3`），并以低优先级和 PGID 清理防止孤儿进程拖慢主机。
- 申请临时完整凭据（`owner-request ask`）支持按需指定 `--tier cli|browser|heavy`（默认自动识别）：审批后若当前容量满会自动入队等待而非作废，纯 `cli` 任务延迟启动桌面/Chrome，任务连续 20 分钟无活跃命令且无后台进程时会自动收口。
