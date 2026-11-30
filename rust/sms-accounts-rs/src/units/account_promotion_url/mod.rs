//! PyO3 bindings for `account-promotion-url-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn coupon_url_for_campaign_inner(campaign_id: Option<String>) -> Result<String, String> {
    let out = port::coupon_url_for_campaign(campaign_id)?;
    Ok(out)
}

/// `coupon_url_for_campaign`.
#[pyfunction]
#[pyo3(name = "coupon_url_for_campaign", signature = (campaign_id=String::from("")))]
fn coupon_url_for_campaign(campaign_id: Option<String>) -> PyResult<String> {
    coupon_url_for_campaign_inner(campaign_id).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_promotion_url")?;
    sub.add_function(wrap_pyfunction!(coupon_url_for_campaign, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
