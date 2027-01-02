// Generated from packages/plugin-protocol/protocol.json. Edit the protocol and run generate.py.
use crate::Value;

fn integer(value: &Value) -> Option<i64> {
    match value {
        Value::Number(n) => n.parse().ok(),
        _ => None,
    }
}

fn object(value: &Value, fields: &[(&str, &str)]) -> bool {
    let Value::Object(map) = value else { return false };
    map.keys().all(|k| fields.iter().any(|f| f.0 == k)) &&
        fields.iter().all(|(key, ty)| match map.get(*key) {
            Some(v) => valid_wire(ty.trim_start_matches('?'), v),
            None => ty.starts_with('?'),
        })
}

fn list(value: &Value, item: &str, lo: usize, hi: usize) -> bool {
    matches!(value, Value::Array(values) if (lo..=hi).contains(&values.len()) &&
        values.iter().all(|v| valid_wire(item, v)))
}

fn map_of(value: &Value, key: &str, item: &str, hi: usize) -> bool {
    matches!(value, Value::Object(values) if values.len() <= hi &&
        values.iter().all(|(k,v)| valid_wire(key, &Value::String(k.clone())) && valid_wire(item,v)))
}

fn pattern(value: &Value, kind: &str) -> bool {
    let Value::String(s) = value else { return false };
    let initial = |c: u8| c.is_ascii_lowercase() || c.is_ascii_digit();
    let byte = |c: u8| initial(c) || matches!(c, b'.' | b'-');
    match kind {
        "Identifier" => (1..=128).contains(&s.len()) && initial(s.as_bytes()[0])
            && initial(s.as_bytes()[s.len()-1]) && s.bytes().all(|c| byte(c) || c == b'_'),
        "Digest" => s.strip_prefix("sha256:").is_some_and(|d| d.len() == 64 &&
            d.bytes().all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))),
        "Capability" => (1..=64).contains(&s.len()) && s.as_bytes()[0].is_ascii_lowercase() && s.bytes().all(byte),
        "Major" => (1..=4).contains(&s.len()) && !s.starts_with('0') && s.bytes().all(|c| c.is_ascii_digit()),
        _ => false,
    }
}

pub const API: &str = "candlescope.public-api/1";
pub const CAPABILITIES: &[(&str,&str)] = &[("data", "1"), ("indicators", "1"), ("charts", "1"), ("workspace", "1"), ("workspace", "2"), ("commands", "1"), ("events", "1"), ("storage", "1"), ("services", "1"), ("history", "1"), ("alerts", "1"), ("scanners", "1"), ("sets", "1"), ("programs", "1"), ("isolated-views", "1"), ("tasks", "1"), ("notifications", "1")];
pub const ERRORS: &[(&str,&str)] = &[("CAPABILITY_REQUIRED", "Update the host or select a release with compatible requirements."), ("CAPABILITY_OPTIONAL", "Optional features are unavailable. Other compatible features remain usable."), ("INVALID_INPUT", "Check the declared type, range and input identity."), ("NO_COVERAGE", "The requested interval does not have complete evidence."), ("SERVICE_UNAVAILABLE", "Activate the named service provider first."), ("SERVICE_SCOPE", "Review the field, market and data-use scope on both sides."), ("SERVICE_VERSION", "Choose a compatible provider version."), ("SET_ARCHIVE_CHANGED", "Select the packages matching the saved lock.")];
pub fn valid_wire(name: &str, value: &Value) -> bool {
    match name {
        "object" => matches!(value, Value::Object(_)),
        "string" => matches!(value, Value::String(_)),
        "boolean" => matches!(value, Value::Bool(_)),
        "number" => matches!(value, Value::Number(s) if s.parse::<f64>().is_ok_and(|v| v.abs() <= 9007199254740991.0)),
        "ManifestSchema" => matches!(value, Value::String(s) if matches!(s.as_str(), "candlescope.unified-plugin/1")),
        "SetSchema" => matches!(value, Value::String(s) if matches!(s.as_str(), "candlescope.plugin-set/1")),
        "Trust" => matches!(value, Value::String(s) if matches!(s.as_str(), "restricted" | "full-trust")),
        "EntryKind" => matches!(value, Value::String(s) if matches!(s.as_str(), "frontend" | "backend" | "desktop" | "sandbox-view" | "sidecar" | "data")),
        "Runtime" => matches!(value, Value::String(s) if matches!(s.as_str(), "python-module" | "native-executable" | "java-jar" | "node-module" | "wasm-component")),
        "ApiVersion" => matches!(integer(value), Some(1 | 2)),
        "CandleField" => matches!(value, Value::String(s) if matches!(s.as_str(), "open" | "high" | "low" | "close" | "volume")),
        "Operation" => matches!(value, Value::String(s) if matches!(s.as_str(), "mean" | "sum" | "minimum" | "maximum" | "change" | "deviation" | "upperBand" | "lowerBand")),
        "WindowVersion" => matches!(integer(value), Some(1)),
        "PinKind" => matches!(value, Value::String(s) if matches!(s.as_str(), "source" | "archive")),
        "MethodMode" => matches!(value, Value::String(s) if matches!(s.as_str(), "query" | "subscription" | "command")),
        "ScalarType" => matches!(value, Value::String(s) if matches!(s.as_str(), "integer" | "text" | "boolean" | "number")),
        "ProgramVersion" => matches!(integer(value), Some(2)),
        "ViewProtocol" => matches!(value, Value::String(s) if matches!(s.as_str(), "candlescope.workspace-view/1")),
        "ViewAction" => matches!(value, Value::String(s) if matches!(s.as_str(), "ready" | "select" | "height" | "notice")),
        "MarketKind" => matches!(value, Value::String(s) if matches!(s.as_str(), "series-provider/1" | "series-export/1" | "series-import/1" | "service-method/1" | "service-use/1" | "workspace/1" | "indicator/1" | "scanner/1" | "event-source/1" | "panel/1" | "chart-layer/1" | "menu-item/1" | "symbol-provider/2" | "market-data-provider/2")),
        "MarketBlock" => matches!(value, Value::String(s) if matches!(s.as_str(), "revoked" | "owner" | "current" | "isolation" | "platform" | "host" | "size" | "migration" | "blocked")),
        "ContributionKind" => matches!(value, Value::String(s) if matches!(s.as_str(), "series-provider/1" | "series-export/1" | "series-import/1" | "service-method/1" | "service-use/1" | "workspace/1" | "indicator/1" | "scanner/1" | "practice-account/1" | "practice-ticket/1" | "event-source/1" | "panel/1" | "chart-layer/1" | "menu-item/1" | "symbol-provider/2" | "market-data-provider/2")),
        "PublicError" => matches!(value, Value::String(s) if matches!(s.as_str(), "CAPABILITY_REQUIRED" | "CAPABILITY_OPTIONAL" | "INVALID_INPUT" | "NO_COVERAGE" | "SERVICE_UNAVAILABLE" | "SERVICE_SCOPE" | "SERVICE_VERSION" | "SET_ARCHIVE_CHANGED")),
        "Opcode" => matches!(value, Value::String(s) if matches!(s.as_str(), "sample" | "field" | "constant" | "abs" | "negate" | "lag" | "sqrt" | "add" | "subtract" | "multiply" | "divide" | "minimum" | "maximum" | "greater" | "less" | "equal" | "prior" | "select")),
        "Identifier" => pattern(value, name),
        "Digest" => pattern(value, name),
        "Capability" => pattern(value, name),
        "Major" => pattern(value, name),
        "WindowLength" => matches!(integer(value), Some(1..=256)),
        "Capabilities" => map_of(value, "Capability", "Major", 32),
        "Dependencies" => map_of(value, "Identifier", "string", 32),
        "Entries" => list(value, "Entry", 1, 32),
        "Contributions" => list(value, "Contribution", 0, 16),
        "Commands" => list(value, "Command", 0, 16),
        "Permissions" => list(value, "Permission", 0, 64),
        "Targets" => list(value, "string", 0, 16),
        "Permission" => valid_wire("string", value) || valid_wire("Scope", value),
        "Pins" => list(value, "Pin", 1, 256),
        "ProgramLength" => matches!(integer(value), Some(1..=4096)),
        "EpochMs" => matches!(integer(value), Some(0..=8640000000000000)),
        "Index" => matches!(integer(value), Some(0..=31)),
        "Arguments" => list(value, "Index", 1, 3),
        "Instructions" => list(value, "Instruction", 1, 32),
        "SurfaceHeight" => matches!(integer(value), Some(120..=540)),
        "SurfaceTargets" => list(value, "ChartTarget", 1, 24),
        "RowIndex" => matches!(integer(value), Some(0..=63)),
        "MessageSequence" => matches!(integer(value), Some(1..=2147483647)),
        "OverviewFeatures" => list(value, "Feature", 0, 16),
        "OverviewServices" => list(value, "ServiceRequirement", 0, 16),
        "Window" => object(value, &[("version", "WindowVersion"), ("operation", "Operation"), ("length", "WindowLength")]),
        "Entry" => object(value, &[("id", "Identifier"), ("kind", "EntryKind"), ("path", "string"), ("runtime", "?Runtime"), ("startup", "?Targets")]),
        "Command" => object(value, &[("id", "Identifier"), ("title", "string"), ("entryId", "Identifier"), ("exampleInput", "?object")]),
        "Scope" => object(value, &[("id", "string"), ("scope", "object")]),
        "Contribution" => object(value, &[("id", "Identifier"), ("kind", "ContributionKind"), ("entryId", "Identifier"), ("configuration", "object")]),
        "Manifest" => object(value, &[("schema", "ManifestSchema"), ("id", "Identifier"), ("name", "string"), ("version", "string"), ("hostApiVersion", "ApiVersion"), ("trust", "Trust"), ("entries", "Entries"), ("commands", "?Commands"), ("contributions", "?Contributions"), ("permissions", "?Permissions"), ("dependencies", "?Dependencies"), ("requires", "?Capabilities"), ("optional", "?Capabilities")]) && !matches!(value, Value::Object(m) if m.get("hostApiVersion").and_then(integer) == Some(1) && (m.contains_key("contributions") || m.contains_key("requires") || m.contains_key("optional"))),
        "Pin" => object(value, &[("pluginId", "Identifier"), ("version", "string"), ("kind", "PinKind"), ("sha256", "Digest")]),
        "SetLock" => object(value, &[("schema", "SetSchema"), ("artifacts", "Pins")]),
        "Instruction" => object(value, &[("op", "Opcode"), ("field", "?CandleField"), ("value", "?number"), ("args", "?Arguments"), ("period", "?ProgramLength")]),
        "Program" => object(value, &[("version", "ProgramVersion"), ("length", "ProgramLength"), ("warmup", "ProgramLength"), ("steps", "Instructions"), ("anchorMs", "?EpochMs")]),
        "ChartTarget" => object(value, &[("key", "string"), ("exchange", "string"), ("marketType", "string"), ("symbol", "string")]),
        "Surface" => object(value, &[("entryId", "Identifier"), ("height", "SurfaceHeight"), ("focusColumn", "?string"), ("markets", "?SurfaceTargets")]),
        "SurfaceMessage" => object(value, &[("type", "ViewAction"), ("sequence", "MessageSequence"), ("challenge", "string"), ("row", "?RowIndex"), ("height", "?SurfaceHeight"), ("revision", "?MessageSequence")]),
        "Feature" => object(value, &[("id", "Identifier"), ("kind", "ContributionKind"), ("title", "?string")]),
        "ServiceRequirement" => object(value, &[("provider", "Identifier"), ("version", "string"), ("beforeVersion", "?string")]),
        "PackageOverview" => object(value, &[("pluginId", "Identifier"), ("version", "string"), ("name", "string"), ("packageSha256", "Digest"), ("requires", "Capabilities"), ("optional", "Capabilities"), ("dependencies", "Dependencies"), ("services", "OverviewServices"), ("features", "OverviewFeatures")]),
        _ => false,
    }
}

#[cfg(test)]
#[test]
fn public_wire_cases() {
    assert_eq!(valid_wire("Window", &crate::parse_json(r##"{"version":1,"length":256,"operation":"mean"}"##).unwrap()), true);
    assert_eq!(valid_wire("Window", &crate::parse_json(r##"{"version":1,"length":0,"operation":"mean"}"##).unwrap()), false);
    assert_eq!(valid_wire("Window", &crate::parse_json(r##"{"version":1,"length":2,"operation":"mean","new":true}"##).unwrap()), false);
    assert_eq!(valid_wire("Capabilities", &crate::parse_json(r##"{"indicators":"1","charts":"1"}"##).unwrap()), true);
    assert_eq!(valid_wire("Capabilities", &crate::parse_json(r##"{"!invalid":"1"}"##).unwrap()), false);
    assert_eq!(valid_wire("Capabilities", &crate::parse_json(r##"{"charts":"01"}"##).unwrap()), false);
    assert_eq!(valid_wire("Manifest", &crate::parse_json(r##"{"schema":"candlescope.unified-plugin/1","id":"example.simple","name":"Demo","version":"1.0.0","hostApiVersion":2,"trust":"restricted","requires":{"data":"1"},"entries":[{"id":"catalog","kind":"data","path":"catalog.json"}]}"##).unwrap()), true);
    assert_eq!(valid_wire("Manifest", &crate::parse_json(r##"{"schema":"candlescope.unified-plugin/1","entries":[]}"##).unwrap()), false);
    assert_eq!(valid_wire("Program", &crate::parse_json(r##"{"version":2,"length":32,"warmup":1,"steps":[{"op":"sample"}]}"##).unwrap()), true);
    assert_eq!(valid_wire("Program", &crate::parse_json(r##"{"version":2,"length":3,"warmup":1,"steps":[{"op":"exec"}]}"##).unwrap()), false);
    assert_eq!(valid_wire("Surface", &crate::parse_json(r##"{"entryId":"chart","height":210}"##).unwrap()), true);
    assert_eq!(valid_wire("Surface", &crate::parse_json(r##"{"entryId":"canvas","height":544}"##).unwrap()), false);
    assert_eq!(valid_wire("SurfaceMessage", &crate::parse_json(r##"{"type":"command","challenge":"x","sequence":1}"##).unwrap()), false);
    assert_eq!(valid_wire("PackageOverview", &crate::parse_json(r##"{"pluginId":"demo.smooth","version":"0.1.0","name":"Demo","packageSha256":"sha256:5555555555555555555555555555555555555555555555555555555555555555","requires":{"programs":"1"},"optional":{},"dependencies":{},"features":[{"id":"v","kind":"indicator/1","title":"Demo"}],"services":[]}"##).unwrap()), true);
    assert_eq!(valid_wire("PackageOverview", &crate::parse_json(r##"{"pluginId":"demo.smooth","version":"0.1.0","name":"Demo","packageSha256":"wrong","requires":{"programs":"1"},"optional":{},"dependencies":{},"features":[{"id":"v","kind":"indicator/1","title":"Demo"}],"services":[]}"##).unwrap()), false);
    assert_eq!(valid_wire("PackageOverview", &crate::parse_json(r##"{"pluginId":"demo.smooth","version":"0.1.0","name":"Demo","packageSha256":"sha256:5555555555555555555555555555555555555555555555555555555555555555","requires":{"programs":"1"},"optional":{},"dependencies":{},"features":[{"id":"v","kind":"indicator/1","title":"Demo"}],"services":[],"enabled":true}"##).unwrap()), false);
    assert_eq!(valid_wire("MarketKind", &crate::parse_json(r##""workspace/1""##).unwrap()), true);
    assert_eq!(valid_wire("MarketKind", &crate::parse_json(r##""practice-account/1""##).unwrap()), false);
    assert_eq!(valid_wire("MarketBlock", &crate::parse_json(r##""owner""##).unwrap()), true);
    assert_eq!(valid_wire("MarketBlock", &crate::parse_json(r##""invalid""##).unwrap()), false);
}

#[derive(Clone, Copy, Debug)]
pub struct Window<'a>(&'a Value);
impl<'a> Window<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Window", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn version(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["version"] } else { unreachable!() }
    }
    pub fn operation(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["operation"] } else { unreachable!() }
    }
    pub fn length(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["length"] } else { unreachable!() }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Entry<'a>(&'a Value);
impl<'a> Entry<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Entry", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["id"] } else { unreachable!() }
    }
    pub fn kind(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["kind"] } else { unreachable!() }
    }
    pub fn path(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["path"] } else { unreachable!() }
    }
    pub fn runtime(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("runtime") } else { None }
    }
    pub fn startup(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("startup") } else { None }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Command<'a>(&'a Value);
impl<'a> Command<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Command", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["id"] } else { unreachable!() }
    }
    pub fn title(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["title"] } else { unreachable!() }
    }
    pub fn entry_id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["entryId"] } else { unreachable!() }
    }
    pub fn example_input(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("exampleInput") } else { None }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Scope<'a>(&'a Value);
impl<'a> Scope<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Scope", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["id"] } else { unreachable!() }
    }
    pub fn scope(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["scope"] } else { unreachable!() }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Contribution<'a>(&'a Value);
impl<'a> Contribution<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Contribution", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["id"] } else { unreachable!() }
    }
    pub fn kind(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["kind"] } else { unreachable!() }
    }
    pub fn entry_id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["entryId"] } else { unreachable!() }
    }
    pub fn configuration(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["configuration"] } else { unreachable!() }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Manifest<'a>(&'a Value);
impl<'a> Manifest<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Manifest", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn schema(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["schema"] } else { unreachable!() }
    }
    pub fn id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["id"] } else { unreachable!() }
    }
    pub fn name(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["name"] } else { unreachable!() }
    }
    pub fn version(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["version"] } else { unreachable!() }
    }
    pub fn host_api_version(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["hostApiVersion"] } else { unreachable!() }
    }
    pub fn trust(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["trust"] } else { unreachable!() }
    }
    pub fn entries(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["entries"] } else { unreachable!() }
    }
    pub fn commands(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("commands") } else { None }
    }
    pub fn contributions(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("contributions") } else { None }
    }
    pub fn permissions(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("permissions") } else { None }
    }
    pub fn dependencies(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("dependencies") } else { None }
    }
    pub fn requires(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("requires") } else { None }
    }
    pub fn optional(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("optional") } else { None }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Pin<'a>(&'a Value);
impl<'a> Pin<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Pin", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn plugin_id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["pluginId"] } else { unreachable!() }
    }
    pub fn version(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["version"] } else { unreachable!() }
    }
    pub fn kind(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["kind"] } else { unreachable!() }
    }
    pub fn sha256(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["sha256"] } else { unreachable!() }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct SetLock<'a>(&'a Value);
impl<'a> SetLock<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("SetLock", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn schema(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["schema"] } else { unreachable!() }
    }
    pub fn artifacts(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["artifacts"] } else { unreachable!() }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Instruction<'a>(&'a Value);
impl<'a> Instruction<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Instruction", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn op(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["op"] } else { unreachable!() }
    }
    pub fn field(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("field") } else { None }
    }
    pub fn value(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("value") } else { None }
    }
    pub fn args(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("args") } else { None }
    }
    pub fn period(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("period") } else { None }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Program<'a>(&'a Value);
impl<'a> Program<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Program", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn version(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["version"] } else { unreachable!() }
    }
    pub fn length(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["length"] } else { unreachable!() }
    }
    pub fn warmup(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["warmup"] } else { unreachable!() }
    }
    pub fn steps(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["steps"] } else { unreachable!() }
    }
    pub fn anchor_ms(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("anchorMs") } else { None }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct ChartTarget<'a>(&'a Value);
impl<'a> ChartTarget<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("ChartTarget", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn key(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["key"] } else { unreachable!() }
    }
    pub fn exchange(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["exchange"] } else { unreachable!() }
    }
    pub fn market_type(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["marketType"] } else { unreachable!() }
    }
    pub fn symbol(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["symbol"] } else { unreachable!() }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Surface<'a>(&'a Value);
impl<'a> Surface<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Surface", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn entry_id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["entryId"] } else { unreachable!() }
    }
    pub fn height(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["height"] } else { unreachable!() }
    }
    pub fn focus_column(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("focusColumn") } else { None }
    }
    pub fn markets(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("markets") } else { None }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct SurfaceMessage<'a>(&'a Value);
impl<'a> SurfaceMessage<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("SurfaceMessage", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn type_field(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["type"] } else { unreachable!() }
    }
    pub fn sequence(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["sequence"] } else { unreachable!() }
    }
    pub fn challenge(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["challenge"] } else { unreachable!() }
    }
    pub fn row(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("row") } else { None }
    }
    pub fn height(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("height") } else { None }
    }
    pub fn revision(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("revision") } else { None }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Feature<'a>(&'a Value);
impl<'a> Feature<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("Feature", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["id"] } else { unreachable!() }
    }
    pub fn kind(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["kind"] } else { unreachable!() }
    }
    pub fn title(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("title") } else { None }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct ServiceRequirement<'a>(&'a Value);
impl<'a> ServiceRequirement<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("ServiceRequirement", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn provider(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["provider"] } else { unreachable!() }
    }
    pub fn version(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["version"] } else { unreachable!() }
    }
    pub fn before_version(&self) -> Option<&'a Value> {
        if let Value::Object(m) = self.0 { m.get("beforeVersion") } else { None }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct PackageOverview<'a>(&'a Value);
impl<'a> PackageOverview<'a> {
    pub fn checked(value: &'a Value) -> Option<Self> {
        valid_wire("PackageOverview", value).then_some(Self(value))
    }
    pub fn wire_value(&self) -> &'a Value { self.0 }
    pub fn plugin_id(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["pluginId"] } else { unreachable!() }
    }
    pub fn version(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["version"] } else { unreachable!() }
    }
    pub fn name(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["name"] } else { unreachable!() }
    }
    pub fn package_sha256(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["packageSha256"] } else { unreachable!() }
    }
    pub fn requires(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["requires"] } else { unreachable!() }
    }
    pub fn optional(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["optional"] } else { unreachable!() }
    }
    pub fn dependencies(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["dependencies"] } else { unreachable!() }
    }
    pub fn services(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["services"] } else { unreachable!() }
    }
    pub fn features(&self) -> &'a Value {
        if let Value::Object(m) = self.0 { &m["features"] } else { unreachable!() }
    }
}
