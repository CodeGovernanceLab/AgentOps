@boss needs a human: changes owner paths: .github/CODEOWNERS.

**Owner Decision Card**
- **Diff scope**: 4 file(s) (+82/-15)
- **CI checks**: 1 passed, 0 failed
- **AI review**: clean (0 blocking findings)
- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges. Rollback via single `git revert` of squash commit.

**风险卡**
- **风险（PR 作者填写）**: 可能改变评审人。
- **受保护路径**: .github/CODEOWNERS
- **建议回滚**: 合并后如有问题，提交撤销该 PR 的变更；已部署时先确认能否恢复上一版本。
