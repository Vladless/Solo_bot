import type { WebTariffPublic } from "@/components/constructor/blockContent/tariffTypes";

export function tariffDetails(tr: WebTariffPublic) {
  const pricePerDay = tr.duration_days > 0 ? tr.price_rub / tr.duration_days : tr.price_rub;
  const devOpts = tr.device_options ?? [];
  const trOptsPos = (tr.traffic_options_gb ?? []).filter((v) => v > 0);
  const isCfg = Boolean(tr.configurable && ((tr.device_options ?? []).length > 0 || (tr.traffic_options_gb ?? []).length > 0));
  const devicesText = devOpts.length > 1
    ? `${Math.min(...devOpts)}–${Math.max(...devOpts)} устр.`
    : tr.device_limit && tr.device_limit > 0 ? `${tr.device_limit} устр.` : "∞ устр.";
  const trafficText = trOptsPos.length > 1
    ? `${Math.min(...trOptsPos)}–${Math.max(...trOptsPos)} ГБ`
    : tr.traffic_limit && tr.traffic_limit > 0 ? `${tr.traffic_limit} ГБ` : "∞";
  return { pricePerDay, devicesText, trafficText, isCfg };
}
