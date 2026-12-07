mod strict;

use serde_json::{json, Value};
use super::{sql, AccountStore};

impl AccountStore {
    pub(crate) fn plugin_state_revision(&self) -> u64 {
        self.database().map(|db| db.account_revision()).unwrap_or(0)
    }
    pub(crate) fn plugin_state(&self, provider: &str, id: &str, key: &str) -> Result<Value, String> {
        let record = self.read_record(id).ok_or("账号不存在")?;
        if record.provider() != provider { return Err("账号不属于当前提供商".into()); }
        Ok(record.get("pluginState").and_then(|state| state.get(key)).cloned()
            .unwrap_or_else(|| json!({ "revision": 0, "schema": 1, "value": null })))
    }

    pub(crate) fn plugin_state_compare_exchange(
        &self, provider: &str, id: &str, key: &str, expected: u64, schema: u32, value: Value,
    ) -> Result<Value, String> {
        if key.is_empty() || key.len() > 160 || schema == 0 || value.to_string().len() > 256 * 1024 {
            return Err("插件状态名称、版本或大小无效".into());
        }
        let guard = self.guard();
        self.with_conn_mut(&guard, |conn| {
            let tx = conn.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
            let Some(mut record) = sql::load_by_id(&tx, id)? else { return Ok(Err("账号不存在".to_string())) };
            if record.provider() != provider { return Ok(Err("账号归属已变化".to_string())); }
            let mut state = record.get("pluginState").and_then(Value::as_object).cloned().unwrap_or_default();
            let revision = state.get(key).and_then(|entry| entry["revision"].as_u64()).unwrap_or(0);
            if revision != expected { return Ok(Ok(json!({ "updated": false, "revision": revision }))); }
            if !state.contains_key(key) && state.len() >= 128 { return Ok(Err("账号插件状态条数超过上限".into())); }
            let revision = revision.checked_add(1).ok_or(rusqlite::Error::InvalidQuery)?;
            state.insert(key.into(), json!({ "revision": revision, "schema": schema, "value": value }));
            if serde_json::to_vec(&state).map(|bytes| bytes.len()).unwrap_or(usize::MAX) > 2 * 1024 * 1024 {
                return Ok(Err("账号插件状态总量超过 2 MiB".into()));
            }
            record.set("pluginState", Value::Object(state));
            sql::update_in_place(&tx, &record)?;
            tx.commit()?;
            Ok(Ok(json!({ "updated": true, "revision": revision })))
        }).map_err(|error| error.message)?
    }

    pub(crate) fn plugin_states_for_provider(&self, provider: &str, key: &str) -> Vec<(String, Value)> {
        self.read_provider(provider).iter()
            .filter(|record| catalog_account_visible(provider, record.enabled(), record.has_credentials()))
            .filter_map(|record| record.get("pluginState").and_then(|state| state.get(key))
                .map(|value| (record.id().to_string(), value.clone())))
            .collect()
    }
}

/// 聚合模型目录时，这条账号算不算进来。
///
/// 通用口径是「启用且有凭证」：禁用账号的目录不参与聚合。Accio 两站例外 ——
/// 它们的目录是 provider 级事实（账号之间不做模型权限门禁，见
/// `plugin_host::wasm::catalog::enforces_permissions`）。若对它们也按开关过滤，
/// 唯一拉过目录的账号被禁用后，其余从未成功拉过目录的启用账号会让这一家的
/// 模型清单整片变空（账号页显示启用，模型页却一条都没有）。
fn catalog_account_visible(provider: &str, enabled: bool, has_credentials: bool) -> bool {
    has_credentials && (enabled || super::is_accio_family(provider))
}

#[cfg(test)]
mod tests {
    use super::catalog_account_visible;

    #[test]
    fn disabled_accio_accounts_stay_in_catalog() {
        assert!(catalog_account_visible("accio-cn", false, true));
        assert!(catalog_account_visible("accio", false, true));
    }

    #[test]
    fn disabled_other_accounts_leave_catalog() {
        assert!(!catalog_account_visible("zcode", false, true));
        assert!(!catalog_account_visible("monkeycode", false, true));
    }

    #[test]
    fn credentials_remain_required() {
        assert!(!catalog_account_visible("accio-cn", true, false));
        assert!(!catalog_account_visible("accio-cn", false, false));
    }
}
