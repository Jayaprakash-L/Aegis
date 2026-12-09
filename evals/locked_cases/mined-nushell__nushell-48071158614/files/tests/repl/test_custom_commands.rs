use nu_protocol::{ParseError, ShellError, Type};
use nu_test_support::{prelude::*, tester::NuTester};
use pretty_assertions::assert_matches;
use rstest::rstest;

#[test]
fn no_scope_leak1() -> Result {
    let err = test()
        .run("if false { let $x = 10 } else { let $x = 20 }; $x")
        .expect_parse_error()?;
    assert_matches!(err, ParseError::VariableNotFound(_, _));
    Ok(())
}

#[test]
fn no_scope_leak2() -> Result {
    let err = test()
        .run("def foo [] { $x }; def bar [] { let $x = 10; foo }; bar")
        .expect_parse_error()?;
    assert_matches!(err, ParseError::VariableNotFound(_, _));
    Ok(())
}

#[test]
fn no_scope_leak3() -> Result {
    test()
        .run("def foo [$x] { $x }; def bar [] { let $x = 10; foo 20}; bar")
        .expect_value_eq(20)
}

#[test]
fn no_scope_leak4() -> Result {
    test()
        .run("def foo [$x] { $x }; def bar [] { let $x = 10; (foo 20) + $x}; bar")
        .expect_value_eq(30)
}

#[test]
fn custom_rest_var() -> Result {
    test()
        .run("def foo [...x] { $x.0 + $x.1 }; foo 10 80")
        .expect_value_eq(90)
}

#[test]
fn def_twice_should_fail() -> Result {
    let err = test()
        .run(r#"def foo [] { "foo" }; def foo [] { "bar" }"#)
        .expect_parse_error()?;
    assert_matches!(err, ParseError::DuplicateCommandDef(_));
    Ok(())
}

#[test]
fn missing_parameters() -> Result {
    let err = test().run("def foo {}").expect_parse_error()?;
    assert_matches!(err, ParseError::Expected("[ or (", _));
    Ok(())
}

#[test]
fn flag_param_value() -> Result {
    test()
        .run("def foo [--bob: int] { $bob + 100 }; foo --bob 55")
        .expect_value_eq(155)
}

#[test]
fn do_rest_args() -> Result {
    test()
        .run("(do { |...rest| $rest } 1 2).1 + 10")
        .expect_value_eq(12)
}

#[test]
fn custom_switch1() -> Result {
    test()
        .run(r#"def florb [ --dry-run ] { if ($dry_run) { "foo" } else { "bar" } }; florb --dry-run"#)
        .expect_value_eq("foo")
}

#[rstest]
fn custom_flag_with_type_checking(
    #[values(
        ("int", "\"3\""),
        ("record<i: int>", "{i: \"\"}"),
        ("list<int>", "[\"\"]")
    )]
    (type_sig, value): (&str, &str),
    #[values("--dry-run", "-d")] flag: &str,
) -> Result {
    let code = format!(
        "
        def florb [{flag}: {type_sig}] {{}}
        let y = {value}
        florb {flag} $y
    "
    );

    test()
        .run(code)
        .expect_error_code_eq("nu::parser::type_mismatch")
}

/// `null` is intentionally allowed for optional named flags: it omits the flag
/// (same as not passing it) rather than type-mismatching.
#[rstest]
fn custom_flag_null_is_omitted(#[values("--dry-run", "-d")] flag: &str) -> Result {
    let code = format!(
        "
        def florb [--dry-run (-d): int] {{ $dry_run }}
        let y = null
        florb {flag} $y
    "
    );

    test().run(code).expect_value_eq(())
}

#[test]
fn custom_switch2() -> Result {
    test()
        .run(r#"def florb [ --dry-run ] { if ($dry_run) { "foo" } else { "bar" } }; florb"#)
        .expect_value_eq("bar")
}

#[test]
fn custom_switch3() -> Result {
    test()
        .run("def florb [ --dry-run ] { $dry_run }; florb --dry-run=false")
        .expect_value_eq(false)
}

#[test]
fn custom_switch4() -> Result {
    test()
        .run("def florb [ --dry-run ] { $dry_run }; florb --dry-run=true")
        .expect_value_eq(true)
}

#[test]
fn custom_switch5() -> Result {
    test()
        .run("def florb [ --dry-run ] { $dry_run }; florb")
        .expect_value_eq(false)
}

#[test]
fn custom_switch6() -> Result {
    test()
        .run("def florb [ --dry-run ] { $dry_run }; florb --dry-run")
        .expect_value_eq(true)
}

// The parser can't check a switch's value typed `any`, so the call checks it.
#[rstest]
#[case::true_(true, true)]
#[case::false_(false, false)]
#[case::null((), false)]
fn custom_switch_value_typed_any(#[case] value: impl IntoValue, #[case] expected: bool) -> Result {
    let cod