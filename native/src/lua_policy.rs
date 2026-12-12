//! Evaluate one untrusted, textual routing suggestion. No state persists across calls.
//! The caller owns authorization, mandatory checks and context allowlists.
use crate::protocol::ErrorCode;
use mlua::{chunk::ChunkMode, HookTriggers, Lua, LuaOptions, MultiValue, StdLib, Table, Value as LuaValue, VmState};
use serde_json::{json, Map, Value};
use std::cell::Cell;
use std::time::Instant;

const MAX_SOURCE: usize = 32 * 1024;
const MAX_MEMORY: usize = 4 * 1024 * 1024;
const MAX_INSTRUCTIONS: u32 = 100_000;
const HOOK_INTERVAL: u32 = 1000;
const MAX_NAMES: usize = 32;
const MAX_NAME: usize = 80;

fn invalid() -> mlua::Error {
    mlua::Error::runtime("invalid policy")
}

// Preserve nulls (including array positions), exact integers and booleans.
// Objects and arrays are copies; policy mutations cannot affect the request.
fn context_value(lua: &Lua, value: &Value) -> mlua::Result<LuaValue> {
    Ok(match value {
        Value::Null => LuaValue::NULL,
        Value::Bool(v) => LuaValue::Boolean(*v),
        Value::Number(v) if v.is_f64() => LuaValue::Number(v.as_f64().ok_or_else(invalid)?),
        Value::Number(v) => LuaValue::Integer(v.as_i64().ok_or_else(invalid)?),
        Value::String(v) => LuaValue::String(lua.create_string(v)?),
        Value::Array(values) => {
            let table = lua.create_table_with_capacity(values.len(), 0)?;
            for (index, item) in values.iter().enumerate() {
                table.raw_set(index + 1, context_value(lua, item)?)?;
            }
            LuaValue::Table(table)
        }
        Value::Object(values) => {
            let table = lua.create_table_with_capacity(0, values.len())?;
            for (key, item) in values {
                table.raw_set(key.as_str(), context_value(lua, item)?)?;
            }
            LuaValue::Table(table)
        }
    })
}

// Decode only this shallow shape. Do not recursively serialize arbitrary Lua
// tables: they can be cyclic, sparse, mixed, or contain executable values.
fn name(value: LuaValue) -> mlua::Result<String> {
    let LuaValue::String(text) = value else { return Err(invalid()) };
    let bytes = text.as_bytes();
    if !(1..=MAX_NAME).contains(&bytes.len())
        || !bytes.iter().enumerate().all(|(i, b)| b.is_ascii_alphanumeric()
            || *b == b'_' || (i > 0 && matches!(b, b'.' | b'-')))
    {
        return Err(invalid());
    }
    Ok(text.to_str()?.to_owned())
}

fn names(value: LuaValue) -> mlua::Result<Vec<String>> {
    let LuaValue::Table(list) = value else { return Err(invalid()) };
    let len = list.raw_len();
    if len > MAX_NAMES { return Err(invalid()); }
    let mut result = vec![String::new(); len];
    for pair in list.pairs::<LuaValue, LuaValue>() {
        let (LuaValue::Integer(index), item) = pair? else { return Err(invalid()) };
        if !(1..=len as i64).contains(&index) { return Err(invalid()); }
        let item = name(item)?;
        if result.contains(&item) { return Err(invalid()); }
        result[index as usize - 1] = item;
    }
    if result.iter().any(String::is_empty) { return Err(invalid()); }
    Ok(result)
}

fn decision(value: LuaValue) -> mlua::Result<Value> {
    let (role, priority, checks, selected) = match value {
        LuaValue::String(_) => (name(value)?, 50, vec![], vec![]),
        LuaValue::Table(table) => {
            for pair in table.pairs::<LuaValue,LuaValue>() {
                match name(pair?.0)?.as_str() {
                    "role" | "priority" | "checks" | "context" => (),
                    _ => return Err(invalid()),
                }
            }
            let LuaValue::Integer(priority) = table.raw_get::<LuaValue>("priority")?
                else { return Err(invalid()) };
            if !(0..=100).contains(&priority) { return Err(invalid()); }
            (name(table.raw_get("role")?)?, priority, names(table.raw_get("checks")?)?,
             names(table.raw_get("context")?)?)
        }
        _ => return Err(invalid()),
    };
    if !matches!(role.as_str(), "helper"|"owner"|"reviewer"|"planner"|"specialist"|"coordinator") {
        return Err(invalid());
    }
    Ok(json!({"role": role, "priority": priority, "checks": checks, "context": selected}))
}

fn evaluate(source: &str, context: &Value, deadline: Instant) -> mlua::Result<Value> {
    let lua = Lua::new_with(StdLib::NONE, LuaOptions::default())?;
    lua.set_memory_limit(MAX_MEMORY)?;
    let env: Table = lua.create_table()?;
    // The base library is implicit in Lua. Expose a fresh table with no
    // metatable and no path to _G, loaders, protected calls or coroutine APIs.
    for key in ["ipairs", "type"] {
        env.raw_set(key, lua.globals().raw_get::<mlua::Function>(key)?)?;
    }
    env.raw_set("null", LuaValue::NULL)?;
    env.raw_set("context", context_value(&lua, context)?)?;
    let remaining = Cell::new(MAX_INSTRUCTIONS);
    lua.set_hook(HookTriggers::new().every_nth_instruction(HOOK_INTERVAL), move |_, _| {
        if remaining.get() <= HOOK_INTERVAL || Instant::now() >= deadline {
            return Err(invalid());
        }
        remaining.set(remaining.get() - HOOK_INTERVAL);
        Ok(VmState::Continue)
    })?;
    let mut values: MultiValue = lua.load(source)
        .set_name("policy").set_mode(ChunkMode::Text).set_environment(env).call(())?;
    if values.len() != 1 || Instant::now() >= deadline { return Err(invalid()); }
    decision(values.pop_front().ok_or_else(invalid)?)
}

pub(crate) fn run(input: &Map<String, Value>, deadline: Instant) -> Result<Value, ErrorCode> {
    let source = input.get("source").and_then(Value::as_str)
        .filter(|s| !s.is_empty() && !s.contains('\0')).ok_or(ErrorCode::InvalidInput)?;
    let context = input.get("context").filter(|v| v.is_object()).ok_or(ErrorCode::InvalidInput)?;
    if input.len() != 2 { return Err(ErrorCode::InvalidInput); }
    if source.len() > MAX_SOURCE { return Err(ErrorCode::CapacityExceeded); }
    // Never return interpreter errors, stack traces or snippets of the input.
    evaluate(source, context, deadline).map_err(|_| ErrorCode::InvalidInput)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    fn policy(source: &str) -> Result<Value,ErrorCode> {
        let input = json!({"source": source, "context": {"n": 2, "items":[null,"unit"], "id":"a.b-1"}});
        run(input.as_object().unwrap(), Instant::now()+Duration::from_secs(2))
    }

    #[test]
    fn text_policy_selects_only_a_closed_decision() {
        let out = policy(r#"
            local checks = {}
            for i,v in ipairs(context.items) do
                if v ~= null then checks[#checks+1] = v end
            end
            if type(context.n) == "number" and context.n == 2 then
                return {role="reviewer", priority=100, checks=checks, context={context.id}}
            end
        "#).unwrap();
        assert_eq!(out,json!({"role":"reviewer","priority":100,"checks":["unit"],"context":["a.b-1"]}));
        assert_eq!(policy("return 'helper'").unwrap(),
            json!({"role":"helper","priority":50,"checks":[],"context":[]}));
    }

    #[test]
    fn no_host_apis_bytecode_or_persistent_state() {
        for api in ["io", "os", "debug", "package", "_G", "require", "load", "loadfile",
                    "dofile", "coroutine", "pcall", "xpcall", "string", "getmetatable",
                    "setmetatable", "collectgarbage", "warn", "print"] {
            assert!(policy(&format!("if {api} == nil then return 'helper' end")).is_ok(), "{api}");
        }
        assert!(policy("return ('hello'):rep(100)").is_err());
        assert!(policy("\x1bLua").is_err());
        assert!(policy("saved='helper'; return saved").is_ok());
        assert!(policy("return saved").is_err());
    }

    #[test]
    fn limits_syntax_and_wrong_shapes_fail_closed() {
        for bad in ["while true do end", "local s='1'; for i=1,28 do s=s..s end; return 'owner'",
            "return 'unknown'", "return 'owner',1", "return 1", "return {role='owner'}", "invalid#",
            "return {role='helper', priority=0, checks={}, context={},skip=true}",
            "local t={}; t[1]=t; return {role='owner',priority=1,checks=t,context={}}"] {
            assert!(policy(bad).is_err(), "{bad}");
        }
        for bad in ["{x=2}", "{[2]='x'}", "{'../x'}", "{'x','x'}", "{false}", "{1}", "{'-a'}"] {
            assert!(policy(&format!("return {{role='owner',priority=1,checks={bad},context={{}}}}")).is_err());
        }
        for bad in ["-1", "101", "false", "'50'", "50.0"] {
            assert!(policy(&format!("return {{role='owner',priority={bad},checks={{}},context={{}}}}")).is_err());
        }
        assert!(policy("return 'owner'").is_ok());
    }
}
