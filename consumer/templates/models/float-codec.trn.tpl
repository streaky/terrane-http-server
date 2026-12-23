function parse-model-float{{ data.precision }} float{{ data.precision }} throws coercion-error; text string
    parsed float{{ data.precision }}|none = rust
        match text.parse::<f{{ data.precision }}>() {
            Ok(value) if value.is_finite() => Some(value),
            _ => None,
        }
    if parsed != none
        return parsed
    throw coercion-error

function encode-model-float{{ data.precision }} document-value; value float{{ data.precision }}
    return (parse-json; ('' + value), (default-json-options;)).value

