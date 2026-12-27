"""Tests for the PermissionEngine."""

import pytest
from mcp.shared.exceptions import McpError
from steerholm.models import AgentPolicy, ToolPermission, ArgumentPolicy
from steerholm.permissions import PermissionEngine, glob_error, glob_matches
from steerholm.errors import AUTHORIZATION_DENIED_CODE


# ─── Fixtures ───────────────────────────────────────────────────────


@pytest.fixture
def engine_read_only():
    policy = AgentPolicy(
        agent_id="readonly",
        permissions={
            "filesystem": [
                ToolPermission(
                    name="read_file",
                    policies=[
                        ArgumentPolicy(
                            arg_name="path",
                            match_type="glob",
                            pattern="/home/user/public/**",
                        )
                    ],
                )
            ]
        },
    )
    return PermissionEngine(policy)


@pytest.fixture
def engine_wildcard():
    policy = AgentPolicy(
        agent_id="admin",
        permissions={"filesystem": [ToolPermission(name="*", policies=[])]},
    )
    return PermissionEngine(policy)


@pytest.fixture
def engine_glob_tools():
    policy = AgentPolicy(
        agent_id="reader",
        permissions={"filesystem": [ToolPermission(name="read_*", policies=[])]},
    )
    return PermissionEngine(policy)


@pytest.fixture
def engine_multi_policy():
    policy = AgentPolicy(
        agent_id="strict",
        permissions={
            "database": [
                ToolPermission(
                    name="query",
                    policies=[
                        ArgumentPolicy(
                            arg_name="sql",
                            match_type="regex",
                            pattern=r"^SELECT\s.*",
                        ),
                        ArgumentPolicy(
                            arg_name="db",
                            match_type="glob",
                            pattern="readonly_db",
                        ),
                    ],
                )
            ]
        },
    )
    return PermissionEngine(policy)


def assert_authorization_denied(exc_info):
    """Helper to verify an McpError has the AUTHORIZATION_DENIED code."""
    assert exc_info.value.error.code == AUTHORIZATION_DENIED_CODE


# ─── Server-Level Permission Tests ──────────────────────────────────


class TestServerPermission:
    def test_allowed_server(self, engine_read_only):
        assert engine_read_only.check_permission(
            "filesystem", "read_file", {"path": "/home/user/public/file.txt"}
        )

    def test_denied_server(self, engine_read_only):
        with pytest.raises(McpError) as exc_info:
            engine_read_only.check_permission("git", "git_status")
        assert_authorization_denied(exc_info)

    def test_denied_unregistered_server(self, engine_wildcard):
        with pytest.raises(McpError) as exc_info:
            engine_wildcard.check_permission("database", "query")
        assert_authorization_denied(exc_info)


# ─── Tool-Level Permission Tests ────────────────────────────────────


class TestToolPermission:
    def test_exact_tool_denied(self, engine_read_only):
        with pytest.raises(McpError) as exc_info:
            engine_read_only.check_permission("filesystem", "write_file")
        assert_authorization_denied(exc_info)

    def test_wildcard_allows_all(self, engine_wildcard):
        assert engine_wildcard.check_permission("filesystem", "write_file")
        assert engine_wildcard.check_permission("filesystem", "delete_file")
        assert engine_wildcard.check_permission("filesystem", "read_file")

    def test_glob_match(self, engine_glob_tools):
        assert engine_glob_tools.check_permission("filesystem", "read_file")
        assert engine_glob_tools.check_permission("filesystem", "read_dir")

    def test_glob_no_match(self, engine_glob_tools):
        with pytest.raises(McpError) as exc_info:
            engine_glob_tools.check_permission("filesystem", "write_file")
        assert_authorization_denied(exc_info)


# ─── Argument Policy Tests ──────────────────────────────────────────


class TestArgumentPolicy:
    def test_glob_path_allowed(self, engine_read_only):
        assert engine_read_only.check_permission(
            "filesystem",
            "read_file",
            {"path": "/home/user/public/docs/readme.md"},
        )

    def test_glob_path_denied(self, engine_read_only):
        with pytest.raises(McpError) as exc_info:
            engine_read_only.check_permission(
                "filesystem",
                "read_file",
                {"path": "/etc/passwd"},
            )
        assert_authorization_denied(exc_info)

    def test_policy_skipped_when_no_args(self, engine_read_only):
        assert engine_read_only.check_permission("filesystem", "read_file")

    def test_wildcard_arg_policy_allows_tools_without_that_arg(self):
        # Regression: `--tool "*" --args "path=..."` must not reject tools that
        # have no `path` argument.
        policy = AgentPolicy(
            agent_id="fs",
            permissions={
                "filesystem": [
                    ToolPermission(
                        name="*",
                        policies=[
                            ArgumentPolicy(
                                arg_name="path",
                                match_type="glob",
                                pattern="/home/user/projects/**",
                            )
                        ],
                    )
                ]
            },
        )
        engine = PermissionEngine(policy)

        # A tool with no `path` argument is allowed (was wrongly denied before).
        assert engine.check_permission("filesystem", "list_allowed_directories", {})
        # A tool that provides `path` is still constrained.
        assert engine.check_permission(
            "filesystem", "read_file", {"path": "/home/user/projects/app.py"}
        )
        with pytest.raises(McpError) as exc_info:
            engine.check_permission(
                "filesystem", "read_file", {"path": "/etc/passwd"}
            )
        assert_authorization_denied(exc_info)

    def test_regex_policy_allowed(self, engine_multi_policy):
        assert engine_multi_policy.check_permission(
            "database",
            "query",
            {"sql": "SELECT * FROM users", "db": "readonly_db"},
        )

    def test_regex_policy_denied(self, engine_multi_policy):
        with pytest.raises(McpError) as exc_info:
            engine_multi_policy.check_permission(
                "database",
                "query",
                {"sql": "DROP TABLE users", "db": "readonly_db"},
            )
        assert_authorization_denied(exc_info)

    def test_glob_literal_policy_denied(self, engine_multi_policy):
        with pytest.raises(McpError) as exc_info:
            engine_multi_policy.check_permission(
                "database",
                "query",
                {"sql": "SELECT 1", "db": "production_db"},
            )
        assert_authorization_denied(exc_info)


# ─── Edge Cases ─────────────────────────────────────────────────────


class TestEdgeCases:
    def test_empty_policy(self):
        engine = PermissionEngine(AgentPolicy(agent_id="empty", permissions={}))
        with pytest.raises(McpError) as exc_info:
            engine.check_permission("any", "any")
        assert_authorization_denied(exc_info)

    def test_policy_with_empty_tool_list(self):
        engine = PermissionEngine(
            AgentPolicy(agent_id="no_tools", permissions={"filesystem": []})
        )
        with pytest.raises(McpError) as exc_info:
            engine.check_permission("filesystem", "read_file")
        assert_authorization_denied(exc_info)


# ─── Error code tests ───────────────────────────────────────────────


class TestErrorCodes:
    def test_denied_error_carries_error_type_data(self, engine_read_only):
        # The code/message facets are covered by test_errors.py; this asserts the
        # engine's denial actually carries the error_type data payload end to end.
        with pytest.raises(McpError) as exc_info:
            engine_read_only.check_permission("git", "git_status")
        assert exc_info.value.error.data == {"error_type": "AUTHORIZATION_DENIED"}


# ─── Multiple Permissions & Regex ──────────────────────────────────


class TestMultipleToolPermissions:
    def test_multiple_patterns_on_same_server(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"fs": [
                ToolPermission(name="read_*"),
                ToolPermission(name="write_file"),
            ]},
        ))
        assert engine.check_permission("fs", "read_file")
        assert engine.check_permission("fs", "read_dir")
        assert engine.check_permission("fs", "write_file")
        with pytest.raises(McpError):
            engine.check_permission("fs", "delete_file")

    def test_a_later_unconstrained_grant_allows(self):
        # Grants are additive: the first matching grant's constraints are not the
        # only ones that count.
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"git": [
                ToolPermission(name="git_*", policies=[
                    ArgumentPolicy(arg_name="repo_path", match_type="glob", pattern="/a/**"),
                ]),
                ToolPermission(name="git_log"),
            ]},
        ))
        assert engine.check_permission("git", "git_log", {"repo_path": "/b/repo"})
        with pytest.raises(McpError, match="repo_path"):
            engine.check_permission("git", "git_status", {"repo_path": "/b/repo"})

    def test_constrained_grants_on_one_tool_combine(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"fs": [
                ToolPermission(name="read_file", policies=[
                    ArgumentPolicy(arg_name="path", match_type="glob", pattern="/a/**"),
                ]),
                ToolPermission(name="read_file", policies=[
                    ArgumentPolicy(arg_name="path", match_type="glob", pattern="/b/**"),
                ]),
            ]},
        ))
        assert engine.check_permission("fs", "read_file", {"path": "/a/x"})
        assert engine.check_permission("fs", "read_file", {"path": "/b/x"})

    def test_all_matching_grants_failing_denies(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"fs": [
                ToolPermission(name="read_file", policies=[
                    ArgumentPolicy(arg_name="path", match_type="glob", pattern="/a/**"),
                ]),
                ToolPermission(name="read_*", policies=[
                    ArgumentPolicy(arg_name="mode", match_type="glob", pattern="text"),
                ]),
            ]},
        ))
        # The first matching grant's denial is the one raised.
        with pytest.raises(McpError) as exc:
            engine.check_permission("fs", "read_file", {"path": "/etc/passwd", "mode": "binary"})
        assert exc.value.error.code == AUTHORIZATION_DENIED_CODE
        assert str(exc.value) == (
            "Argument 'path' value '/etc/passwd' does not satisfy policy.")

    def test_a_regex_that_cannot_compile_does_not_hide_a_later_grant(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"db": [
                ToolPermission(name="query", policies=[
                    ArgumentPolicy(arg_name="sql", match_type="regex", pattern="["),
                ]),
                ToolPermission(name="query"),
            ]},
        ))
        assert engine.check_permission("db", "query", {"sql": "select 1"})

    def test_a_regex_that_cannot_compile_matches_nothing(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"db": [
                ToolPermission(name="query", policies=[
                    ArgumentPolicy(arg_name="sql", match_type="regex", pattern="["),
                ]),
            ]},
        ))
        with pytest.raises(McpError, match="sql"):
            engine.check_permission("db", "query", {"sql": "select 1"})

    def test_a_tool_pattern_that_cannot_compile_matches_nothing(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"fs": [ToolPermission(name="[z-a]"), ToolPermission(name="read_file")]},
        ))
        assert engine.check_permission("fs", "read_file")
        with pytest.raises(McpError, match="not allowed"):
            engine.check_permission("fs", "write_file")

    def test_an_argument_pattern_that_cannot_compile_matches_nothing(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"fs": [
                ToolPermission(name="read_file", policies=[
                    ArgumentPolicy(arg_name="path", match_type="glob", pattern="[z-a]"),
                ]),
                ToolPermission(name="read_file"),
            ]},
        ))
        assert engine.check_permission("fs", "read_file", {"path": "/x"})

    def test_an_argument_pattern_that_cannot_compile_denies_alone(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"fs": [ToolPermission(name="read_file", policies=[
                ArgumentPolicy(arg_name="path", match_type="glob", pattern="[z-a]"),
            ])]},
        ))
        with pytest.raises(McpError, match="path"):
            engine.check_permission("fs", "read_file", {"path": "z"})

    def test_an_unusable_pattern_is_logged_once(self, caplog):
        from steerholm import permissions
        permissions._warn_unusable.cache_clear()
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"db": [ToolPermission(name="query", policies=[
                ArgumentPolicy(arg_name="sql", match_type="regex", pattern="("),
            ])]},
        ))
        with caplog.at_level("WARNING", logger="steerholm.permissions"):
            for _ in range(3):
                with pytest.raises(McpError):
                    engine.check_permission("db", "query", {"sql": "x"})
        assert [r.getMessage() for r in caplog.records].count(
            caplog.records[0].getMessage()) == 1
        assert "'('" in caplog.records[0].getMessage()


class TestNegatedClassEndingInDash:
    # The `-` is literal and must not run into the separator after it.
    def test_it_is_a_usable_pattern(self):
        assert glob_error("[!a-]") is None

    def test_it_excludes_only_what_it_names(self):
        assert glob_matches("[!+-]", ",")
        assert glob_matches("[!+-]", ".")
        assert not glob_matches("[!+-]", "-")
        assert not glob_matches("[!+-]", "+")


class TestRegexAnchoring:
    def test_regex_anchored_at_start_not_end(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"db": [
                ToolPermission(name="query", policies=[
                    ArgumentPolicy(arg_name="sql", match_type="regex", pattern=r"^SELECT"),
                ]),
            ]},
        ))
        assert engine.check_permission("db", "query", {"sql": "SELECT; DROP TABLE"})

    def test_regex_full_match_with_dollar(self):
        engine = PermissionEngine(AgentPolicy(
            agent_id="agent",
            permissions={"db": [
                ToolPermission(name="query", policies=[
                    ArgumentPolicy(arg_name="sql", match_type="regex", pattern=r"^SELECT\s+\w+$"),
                ]),
            ]},
        ))
        assert engine.check_permission("db", "query", {"sql": "SELECT users"})
        with pytest.raises(McpError):
            engine.check_permission("db", "query", {"sql": "SELECT users; DROP TABLE"})


class TestDenialMessagesUseNames:
    """Enforcement matches on ids, but operators must still see names."""

    def _engine(self):
        return PermissionEngine(AgentPolicy(
            agent_id="agt_1111111111111111",
            permissions={"srv_2222222222222222": [ToolPermission(name="read_*")]},
        ))

    def test_an_ungranted_server_is_named_not_shown_as_an_id(self):
        with pytest.raises(McpError) as exc:
            self._engine().check_permission(
                "srv_9999999999999999", "read_file", server_name="database")
        assert "database" in str(exc.value)
        assert "srv_9999999999999999" not in str(exc.value)

    def test_an_ungranted_tool_names_its_server(self):
        with pytest.raises(McpError) as exc:
            self._engine().check_permission(
                "srv_2222222222222222", "write_file", server_name="git")
        assert "git" in str(exc.value)
        assert "srv_2222222222222222" not in str(exc.value)

    def test_the_id_is_the_fallback_when_no_name_is_known(self):
        # A grant whose server has been removed has no name to show.
        with pytest.raises(McpError) as exc:
            self._engine().check_permission("srv_9999999999999999", "read_file")
        assert "srv_9999999999999999" in str(exc.value)


class TestGlobArgumentPolicies:
    """`*` within one level and `**` across levels, as policy-format.mdx says.

    fnmatch was used, whose `*` crosses `/`: `/srv/*` allowed `/srv/a/b`, and
    `/srv/../etc/passwd` matched `/srv/*` and `/srv/**` both."""

    @staticmethod
    def _engine(pattern):
        from steerholm.models import AgentPolicy, ArgumentPolicy, ToolPermission
        return PermissionEngine(AgentPolicy(agent_id="agt_0000000000000000", permissions={
            "srv_0000000000000000": [ToolPermission(name="read", policies=[
                ArgumentPolicy(arg_name="path", match_type="glob", pattern=pattern)])]}))

    def _allows(self, pattern, value):
        try:
            self._engine(pattern).check_permission("srv_0000000000000000", "read", {"path": value})
            return True
        except McpError:
            return False

    @pytest.mark.parametrize("pattern, value, allowed", [
        ("/srv/*", "/srv/a", True),
        ("/srv/*", "/srv/a/b", False),          # one level only
        ("/srv/**", "/srv/a/b", True),
        ("/srv/*", "/srv/../etc/passwd", False),
        ("/srv/**", "/srv/a/../../etc/passwd", False),
        ("/srv/**", "/srv/a..b/c", True),       # `..` as a segment only
        ("file?.txt", "file1.txt", True),
        ("file?.txt", "file/.txt", False),
        ("[ab]*", "apple", True),
        ("[!ab]*", "apple", False),
        ("production", "production", True),
        ("production", "production2", False),
        ("a.b", "axb", False),                  # `.` is literal
        # Character classes read as fnmatch reads them:
        ("[!]a]", "b", True),                   # `]` first in a class is a member
        ("[!]a]", "]", False),
        ("[^a]x", "bx", False),                 # `^` is a member, not negation
        ("[^a]x", "^x", True),
        ("[a&&b]", "&", True),                  # not a set operation
        ("[!a]", "/", False),                   # a negated class stays within a level
        ("/srv/[!x]*", "/srv/a/b", False),
        ("[", "[", True),                       # unclosed: a literal `[`
    ])
    def test_matches_as_documented(self, pattern, value, allowed):
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("error")      # no pattern may lean on a regex quirk
            assert self._allows(pattern, value) is allowed

    @pytest.mark.parametrize("pattern, value, allowed", [
        ("C:\\srv\\*", "c:/srv/a", True),       # either separator, any case — as fnmatch was there
        ("C:\\srv\\*", "C:\\srv\\a\\b", False),
        ("C:\\srv\\**", "C:\\srv\\a\\b", True),
        ("C:\\srv\\*", "C:\\srv\\..\\Windows", False),
    ])
    def test_on_windows(self, monkeypatch, pattern, value, allowed):
        monkeypatch.setattr("sys.platform", "win32")
        assert self._allows(pattern, value) is allowed


def test_tool_patterns_follow_the_same_glob_rule_as_arguments():
    # They used fnmatch, whose `*` crosses `/`; now one rule covers both.
    from steerholm.models import AgentPolicy, ToolPermission
    from steerholm.permissions import PermissionEngine
    engine = PermissionEngine(AgentPolicy(agent_id="agt_1", permissions={
        "srv": [ToolPermission(name="read_*", policies=[])]}))
    assert engine.check_permission("srv", "read_file")
    with pytest.raises(Exception, match="not allowed"):
        engine.check_permission("srv", "read_dir/x")
