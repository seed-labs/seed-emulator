# 用作者 EM 函数拟合审计样本

[runAuthorEm.py](runAuthorEm.py) 在宿主机读取独立审计探测的原始应答并输出每个阶段的条件转发概率。在 mini-internet 目录使用 Python 3 和 NumPy 运行以下命令。脚本默认从案例的 [upstream/](../../upstream/README.md) 读取作者原文件，校验 SHA-256 后仅载入 `em_estimate_layers_full`。可用 `--upstream` 指定相同提交的另一份检出。

```bash
python3 testing/runAuthorEm.py --audit results/audit.json --output /tmp/baywatch-author-em.json
```

每条审计记录是同一 UDP 流标识在 TTL 1、2 的两个回复。封装按数据批次独立拟合，并在批次内按实际应答的 TTL 1 父接口分组。参与拟合的一对探针必须均收到 ICMP Time Exceeded。返回值 `transitions` 中每行是作者函数进行十轮 EM 更新后给出的转移矩阵行，概率总和为一。行内保存 TTL 2 接口的原始计数和分母，缺少至少一跳的记录按状态组合单列。函数还返回最后一条观测的层后验，该值依赖观测顺序，本报告只使用其转移矩阵。

这里 H 为 1，每个组已知父接口，候选子接口来自本批次的完整应答。初始父分布为 [1]，转移行在已见子接口间均匀初始化，平滑值取作者默认的 1e-10，初始化噪声置零以便复核。在这个可直接观测的特例中，矩阵行约等于完整回复的经验频率。此检验确认原版估计函数可读取仿真测量结果。未应答的分支、跨多个隐藏跳的分流和跨轮预算需其他证据。离线拟合独立于在线探测预算。
