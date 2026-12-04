# CI-BOOTSTRAP-001 — Content Intelligence
日期：2026-12-04 | 首轮开发任务包 | 面向 Codex / OpenCode

目标：独立运行的多模态内容采集与共享程序。先跑通新闻与视频，不建设新闻编辑部或知识库。

## 执行入口
阅读 ARCHITECTURE.md、CONTRACTS.md、TASKS.md、ACCEPTANCE.md，使用 AGENTS.md 作为执行约束。config.example.yaml 为建议配置，schema/content-item.schema.json 为首轮契约。先审计目标仓库是否存在及当前代码，记录 commit 和目录；若空仓库则初始化。不要改动 ai-platform、MindOS 或其他产品。每项任务提交实现、测试、日志及验收结果；不得以 mock 代替真实验收。

## 工程位置
独立仓库建议 wangking211/content-intelligence，与 ai-platform 平级；本包不创建仓库、不包含已实现的程序。若仓库尚不存在，由授权开发者创建。数据目录独立于源码，禁止提交采集数据与凭证。

## 交付顺序
CI-001~003 基础 → CI-004~007 采集 → CI-008~010 存储与运行 → CI-014~015 真实闭环。CI-011~013、016~017 延后。每阶段可单独运行。
