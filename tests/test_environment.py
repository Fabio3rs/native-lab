import unittest

from tests.test_gpu import policy


class EnvironmentPolicyTests(unittest.TestCase):
    def test_defaults_forward_development_variables_without_credentials(self):
        caller = {
            "CC": "",
            "CXX_MODULE_PATH": "/opt/module path",
            "AWS_SECRET_ACCESS_KEY": "private",
            "GITHUB_TOKEN": "private",
            "LD_LIBRARY_PATH": "/opt/optional",
            "HOME": "/caller",
        }
        result = policy.workload_environment(policy.parse_environment({}), caller)
        self.assertEqual(result, {
            "PATH": policy.HOST_PATH,
            "CC": "",
            "CXX_MODULE_PATH": "/opt/module path",
        })

    def test_opt_in_overrides_unset_and_protection(self):
        reserved = policy.PRIVATE_ENV | policy.BLOCKED_ENV | {"NATIVE_LAB_TEST"}
        config = policy.parse_environment({
            "inherit_dev": False,
            "inherit": ["SDK_ROOT", "CUSTOM_BUILD", *reserved],
            "set": {"SDK_ROOT": "/sdk override", "PATH": "/custom", **dict.fromkeys(reserved, "bad")},
            "unset": ["PATH", "HOME"],
        })
        custom = "spaces ' \" $ ` \\ \n"
        caller = {"CC": "cc", "SDK_ROOT": "/sdk", "CUSTOM_BUILD": custom, **dict.fromkeys(reserved, "bad")}
        self.assertEqual(policy.workload_environment(config, caller), {
            "SDK_ROOT": "/sdk override",
            "CUSTOM_BUILD": custom,
        })

    def test_invalid_configuration(self):
        for config in (
            {"inherit_dev": "true"},
            {"inherit": ["not-a-name"]},
            {"unset": ["A=B"]},
            {"set": {"VALID_NAME": 16}},
            {"set": {"VALID_NAME": "\0"}},
        ):
            with self.subTest(config=config), self.assertRaises(policy.PolicyError):
                policy.parse_environment(config)
