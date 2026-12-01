"""SessionStart profile filtering, near-duplicate folding, and line-boundary truncation."""
import os
from unittest.mock import patch

from test_core_regressions import IsolatedCore, core


def _profile_response(explicit_info, implicit_traits=None):
    return {
        "data": {
            "profiles": [
                {
                    "profile_data": {
                        "explicit_info": explicit_info,
                        "implicit_traits": implicit_traits or [],
                    }
                }
            ]
        }
    }


class ProfileHygieneTests(IsolatedCore):
    def test_auto_inject_filters_excluded_categories_and_omits_implicit_traits_by_default(self):
        self.api.return_value = _profile_response(
            explicit_info=[
                {"item_id": "ei_hobby", "category": "兴趣爱好", "description": "养了一只名为星河的桌面电子宠物。"},
                {"item_id": "ei_en_hobby", "category": "Hobbies", "description": "Collects vintage mechanical keyboards."},
                {"item_id": "ei_role", "category": "身份档案", "description": "负责后端搜索服务架构与稳定性建设。"},
            ],
            implicit_traits=[
                {"item_id": "it_1", "description": "工作模式表现为高频切换标签页与输入法修正。"},
            ],
        )
        text = core.profile_text()
        self.assertIn("负责后端搜索服务架构与稳定性建设", text)
        self.assertNotIn("电子宠物", text)
        self.assertNotIn("keyboards", text)
        self.assertNotIn("高频切换标签页", text)

    def test_auto_inject_config_can_reenable_categories_and_implicit_traits(self):
        self.api.return_value = _profile_response(
            explicit_info=[
                {"item_id": "ei_hobby", "category": "兴趣爱好", "description": "喜欢极简风格界面设计。"},
                {"item_id": "ei_role", "category": "身份档案", "description": "负责数据平台研发。"},
            ],
            implicit_traits=[
                {"item_id": "it_1", "description": "在工程实践中追求简洁与高覆盖边界测试。"},
            ],
        )
        with patch.dict(os.environ, {
            "EVEROS_PROFILE_EXCLUDE_CATEGORIES": "none",
            "EVEROS_PROFILE_INCLUDE_TRAITS": "1",
        }):
            text = core.profile_text()
        self.assertIn("喜欢极简风格界面设计", text)
        self.assertIn("负责数据平台研发", text)
        self.assertIn("特质：在工程实践中追求简洁与高覆盖边界测试", text)

    def test_auto_inject_folds_near_duplicate_paraphrases_while_keeping_distinct_items(self):
        self.api.return_value = _profile_response(
            explicit_info=[
                {
                    "item_id": "ei_q4_main",
                    "category": "目标意图",
                    "description": "第四季度以检索平台的落地、效果验证及持续维护为核心，同时推动值班助手在现有排查场景下的提效。",
                },
                {
                    "item_id": "ei_q4_dup1",
                    "category": "目标意图",
                    "description": "Q4 目标为检索平台的落地、效果验证及持续维护，并提升值班助手现有场景的使用效率。",
                },
                {
                    "item_id": "ei_q4_dup2",
                    "category": "目标意图",
                    "description": "Q4 工作目标为推动检索平台落地、进行效果验证与持续维护，并提升值班助手在现有场景中的效率。",
                },
                {
                    "item_id": "ei_q4_dup3",
                    "category": "身份档案",
                    "description": "负责检索平台落地、效果验证与持续维护，并推动值班助手围绕现有排查场景提效。",
                },
                {
                    "item_id": "ei_en_1",
                    "category": "Preferences",
                    "description": "Prefers concise replies with structured bullet points and clear file links.",
                },
                {
                    "item_id": "ei_en_2",
                    "category": "Preferences",
                    "description": "Prefers concise replies using structured bullet points and clear file links.",
                },
                {
                    "item_id": "ei_distinct_1",
                    "category": "偏好与厌恶",
                    "description": "代码交付默认跳过本地编译，直接通过远端流水线执行完整编译与单测验证。",
                },
                {
                    "item_id": "ei_distinct_2",
                    "category": "行为习惯",
                    "description": "撰写技术方案文档时按读者问题组织目录，概念与实现字段分层展示。",
                },
            ]
        )
        text = core.profile_text()
        lines = text.splitlines()
        self.assertEqual(len(lines), 4, lines)
        self.assertIn("第四季度以检索平台的落地", lines[0])
        self.assertIn("Prefers concise replies with structured", lines[1])
        self.assertIn("跳过本地编译", lines[2])
        self.assertIn("按读者问题组织目录", lines[3])

    def test_auto_inject_preserves_distinct_entities_values_scopes_and_negation(self):
        self.api.return_value = _profile_response(
            explicit_info=[
                {"item_id": "ei_py", "category": "Preferences", "description": "Prefers Python for backend services."},
                {"item_id": "ei_ts", "category": "Preferences", "description": "Prefers TypeScript for frontend services."},
                {"item_id": "ei_p1", "category": "Preferences", "description": "Always uses port 8080 for local server."},
                {"item_id": "ei_p2", "category": "Preferences", "description": "Always uses port 9090 for local server."},
                {"item_id": "ei_allow", "category": "Preferences", "description": "Allow automatic deploys to staging."},
                {"item_id": "ei_deny", "category": "Preferences", "description": "Do not allow automatic deploys to staging."},
                {"item_id": "ei_zh_allow", "category": "行为习惯", "description": "允许本地执行单元测试编译。"},
                {"item_id": "ei_zh_deny", "category": "行为习惯", "description": "禁止本地执行单元测试编译。"},
                {"item_id": "ei_react", "category": "专业技能", "description": "前端业务模块优先使用 React 框架开发维护。"},
                {"item_id": "ei_vue", "category": "专业技能", "description": "前端业务模块优先使用 Vue 框架开发维护。"},
                {"item_id": "ei_q3", "category": "目标意图", "description": "Q3 目标为完成服务迁移与稳定性验收。"},
                {"item_id": "ei_q4", "category": "目标意图", "description": "Q4 目标为完成服务迁移与稳定性验收。"},
            ]
        )
        text = core.profile_text(limit=4000)
        lines = text.splitlines()
        self.assertEqual(len(lines), 12, lines)

    def test_auto_inject_truncates_on_complete_line_boundaries(self):
        self.api.return_value = _profile_response(
            explicit_info=[
                {"item_id": "ei_1", "category": "身份档案", "description": "第一条完整画像描述，用于验证整行保留逻辑。"},
                {"item_id": "ei_2", "category": "行为习惯", "description": "第二条完整画像描述，长度超出剩余预算时应整行省略。"},
                {"item_id": "ei_3", "category": "偏好与厌恶", "description": "第三条完整画像描述，不应出现残缺半句。"},
            ]
        )
        with patch.dict(os.environ, {"EVEROS_PROFILE_CHARS": "40"}):
            text = core.profile_text()
        self.assertEqual(text, "- 身份档案：第一条完整画像描述，用于验证整行保留逻辑。")
        self.assertLessEqual(len(text), 40)

    def test_auto_inject_omits_oversized_first_entry_instead_of_cutting_mid_sentence(self):
        self.api.return_value = _profile_response(
            explicit_info=[
                {"item_id": "ei_long", "category": "身份档案", "description": "这是一条非常长的首条画像描述" * 5},
                {"item_id": "ei_short", "category": "偏好与厌恶", "description": "偏好简洁输出。"},
            ]
        )
        with patch.dict(os.environ, {"EVEROS_PROFILE_CHARS": "30"}):
            text = core.profile_text()
        self.assertEqual(text, "- 偏好与厌恶：偏好简洁输出。")

        self.api.return_value = _profile_response(
            explicit_info=[
                {"item_id": "ei_only_long", "category": "身份档案", "description": "这是一条非常长的首条画像描述" * 5},
            ]
        )
        with patch.dict(os.environ, {"EVEROS_PROFILE_CHARS": "30"}):
            self.assertEqual(core.profile_text(), "")

    def test_with_ids_mode_preserves_all_editable_v2_items_for_fix_profile(self):
        self.api.return_value = _profile_response(
            explicit_info=[
                {"item_id": "ei_hobby", "category": "兴趣爱好", "description": "养了一只桌面电子宠物。"},
                {"item_id": "ei_q4_1", "category": "目标意图", "description": "Q4 目标为检索平台落地与效果验证。"},
                {"item_id": "ei_q4_2", "category": "目标意图", "description": "Q4 工作目标为检索平台落地与效果验证。"},
            ],
            implicit_traits=[
                {"item_id": "it_1", "description": "偏好简洁输出。"},
            ],
        )
        text = core.profile_text(limit=8000, with_ids=True)
        for iid in ("ei_hobby", "ei_q4_1", "ei_q4_2", "it_1"):
            self.assertIn(iid, text)
