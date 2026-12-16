sts-lab-final
=============

目标：直接学习上游，实现本机从零训练铁甲战士整局 RL，逐步提升 A10 胜率。

2026-11-27 用户要求：新目录直接学习 AlphaDefect 和 sts2-sim 的实现与操作流程，
不以 sts2-lab 或 sts2-lab-phase2 的架构、训练器、验收结论作为设计基础。
只复用已安装的 Python/PyTorch 和 .NET SDK，不复制旧项目训练代码或实验结果。

入口
----
docs/live-client-integration-task.txt “实机联调任务”快速恢复入口：冻结安装包、启动命令、集中验收、故障处理及训练主线交接（英文）
docs/project-roadmap.txt      当前整体路线图（英文）：Build Track范围、日期、验收、资源与提交材料
docs/first-demo-acceptance.txt 首个原版客户端Demo的流程、验收与Milestone材料要求（英文）
docs/client-bridge.txt        首版Mod与策略服务：支持范围、打包、Windows集中联调及验证边界（英文）
docs/client-bridge-results.txt 首版桥接的实测结果、当前安装包和待验收项（英文）
docs/offline-client-completion.txt 六项离线联调工作的完成审计；新安装包client-package-003，实机验收待进行（英文）
docs/client-acceptance-checklist.txt 后续Windows集中测试与验收清单（英文）
client/StsLabMod/             原版游戏观测与操作适配原型；尚待Windows实机验收
scripts/policy_service.py     本地HTTP策略推理服务（冻结模型、v29公开观测、直接决策）
docs/environment-study.txt    两种环境的工作机制、源码入口、接入差别与当前判断
docs/full-call-chain.txt      从启动、一次决策到 PPO 更新的完整调用链；含 sts2-sim 对照
docs/full-call-chain.mmd      AlphaDefect 训练闭环图（Mermaid 源码）
sources.lock.json             本次检查的上游提交
references/                   两份上游源码，保持原样，不纳入本项目版本控制
probes/SimProbe/               基于 sts2-sim 官方示例的最小接口学习程序
probes/run_probe.py            在独立进程重复执行学习程序，保存结果
artifacts/                    本机编译/运行证据，不纳入版本控制
scripts/lab.py                本机 prepare/check/build/train/eval 入口
scripts/monitor.py            本地只读训练看板，默认 http://127.0.0.1:8765
docs/monitoring.txt           指标含义、访问方法、日志来源和验证范围
configs/ironclad-*.json       从零训练的冒烟与首轮配置
docs/local-training.txt       本机部署、执行步骤与验收标准
docs/stages-1-5-results.txt    前五阶段实测结果、百万步模型、配对评测与复现入口
docs/a10-analysis-and-next-plan.txt  128 局失败诊断、怪物意图核查、下一轮分段训练计划
docs/experiment-round1.txt    当前自主实验：对照/Boss突破/构筑强化，A10胜率优先
docs/experiment-round2-plan.txt  第二轮待执行：课程核查、两条连续训练路线、2000万步首段预算
docs/experiment-round2-runbook.txt  用户更新后的第二轮执行说明：tmux、7小时训练、分段独立评测
docs/experiment-round2-diagnosis.txt  第二轮失败定位、课程分配、同局面交叉测试与下一步建议
docs/experiment-round3-runbook.txt  第三轮：共同v1059起点、后幕课程对照、新增2000万步和独立评测
docs/experiment-round3-results.txt 第三轮最终审计、胜率与课程分析、已复现地图异常（英文）
docs/experiment-round4-plan.txt    第四轮训练方案：共同起点、两组各新增2000万步、独立配对评测与阶段目标（英文）
docs/three-gpu-experiments.txt 三卡独立实验代码与后续启用步骤；仅完成离线调度测试，尚未启动（英文）
docs/experiment-round6-plan.txt 第六轮三卡待实施：前置排查、加强连战/长期回报对照及搜索后续路线（英文）
docs/round6-diagnosis.txt 第六轮前置排查完成：阶段日志与GPU空闲检查修复、1813步原生回归及576次诊断（英文）
docs/round6-next-stage.txt 排查后的执行规划：价值目标监控、三卡真实短测、基线、正式训练与晋级条件（英文）
docs/experiment-round6-runbook.txt 第六轮tmux执行与恢复：会话、阶段门槛、监控、日志和状态入口（英文）
docs/win-rate-priority-plan.txt 12月6日胜率优先审核：延续有效训练、低成本集成、限时搜索与实际GPU资源安排（英文）
docs/experiment-round7-runbook.txt 第七轮本机单4090续训：直接正式训练、两段2000万步、串行配对评测及tmux恢复（英文）
docs/experiment-round7-results.txt 第七轮完整复盘：独立确认9.33%、前中期Boss退步、后期提升、学习曲线与下一轮建议（英文）
docs/experiment-round5-results.txt 第五轮完成：确认38/2048胜、对照比较及整局第二Boss记录缺陷（英文）
docs/experiment-round5-runbook.txt 第五轮启动、tmux恢复、自动评测、采样审计与看板说明（英文）
docs/experiment-round5-plan.txt 第五轮方案：采样记录、连战课程对照、独立评测与阶段目标（已完成）（英文）
docs/round4-boss-diagnosis.txt 第四轮后幕诊断：资源干预、同局面策略对照、课程采样与禁止硬编码决策规则（英文）
docs/experiment-round4-results.txt 第四轮已完成：独立确认5/1024胜、配对比较与第三幕双Boss瓶颈（英文）
docs/experiment-round4-runbook.txt 第四轮执行入口：tmux、预检证据、自动评测与状态恢复（英文）
docs/map-outcome-fix.txt           地图异常已定位并修复：原生战斗判负丢失、配对轨迹与边界回归证据（英文）
runtime/                     独立运行副本（不提交；不修改 references）

研究顺序
--------
1. 学习 AlphaDefect：Sts2Env -> serve -> RunSession -> 游戏逻辑 -> Observation。
2. 学习 sts2-sim：RunState -> RunDriver -> IRunDecisionSource -> CombatEngine。
3. 验证上游示例，明确默认代选、缺少的观测与动作。
4. 根据可用的匹配版本游戏文件和桥接成本，确定训练环境及接口。

2026-11-29：监控、真实 PPO、优化器恢复、性能标定和百万步独立初训均完成。
正式初训 1049186 决策、32 次更新，约 7 分 19 秒；64 局 A10 贪心评测 0 胜，
平均楼层由随机初始化的 2 提升至 17.33，9 局进入第二幕，尚未形成通关能力。
看板 http://127.0.0.1:8765，默认 ironclad-start；远程机器需转发 8765 端口。
历史环境研究状态保留在 docs/environment-study.txt；当前结论见 docs/stages-1-5-results.txt。
采用 AlphaDefect v0.114.0 原版无头宿主；未宣称已实现 sts2-sim 整局训练或客户端逐帧对拍。

从 Git 分支使用此副本
---------------------
进入仓库的 sts-lab-final/ 目录后运行命令。按 sources.lock.json 和
client/sources.lock.json 中的提交准备 references/，上游许可与声明见
third_party/。请自行准备匹配的游戏文件、Python 环境和 .NET SDK，详见
docs/local-training.txt。运行示例前先激活相应的 Python 环境。
历史训练配置中的路径以 sts-lab-final/ 为起点，GPU UUID 为示例值。
请用 nvidia-smi -L 查到的本机 UUID 替换它们，并自行提供续训所需的权重。
原始实验输出、私有记录、游戏资源与依赖副本均未随此分支分发。
