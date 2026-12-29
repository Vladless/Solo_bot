import { DEFAULT_APP_CATALOG, initialPlatform, resolveImportUrl, type AppItem, type AppPlatform, type ConnectTemplates } from "@/components/constructor/blockContent/appCatalog";
import { detectPlatform } from "@/lib/platform-detect";
import { SUBSCRIPTION_IMPORT_SCHEMES } from "@/lib/telegram-webapp";

export type SubscriptionConnectKey = {
  key?: string | null;
  remnawave_link?: string | null;
  panel_type?: string | null;
  subscription_page_url?: string | null;
  actions?: { can_connect_device?: boolean } | null;
};

export type ConnectOptions = { app?: AppItem | null; platform?: AppPlatform; connect?: ConnectTemplates | null };
export type SubscriptionDestination = { href: string; target: "_blank" | "_self" };

function isWebUrl(value: string) {
  if (!/^https?:\/\//i.test(value)) return false;
  try {
    const url = new URL(value);
    return Boolean(url.hostname && !url.username && !url.password) && isUsableLink(value);
  } catch { return false; }
}

function isUsableLink(value: string) {
  if (!value || /[\u0000-\u001f\u007f]/.test(value)) return false;
  let decoded = value;
  try { decoded = decodeURIComponent(value); } catch {}
  return !/[•●]{3,}/u.test(decoded) && !/^[\s*•●◦·∙]+$/u.test(decoded);
}

export function isRemnawaveSubscription(key: SubscriptionConnectKey | null | undefined): boolean {
  const panel = key?.panel_type?.trim().toLowerCase();
  if (panel) return panel === "remnawave";
  return Boolean(key?.remnawave_link?.trim() || key?.subscription_page_url?.trim());
}

export function resolveSubscriptionConnect(key: SubscriptionConnectKey | null | undefined, options: ConnectOptions = {}): SubscriptionDestination | null {
  if (!key || key.actions?.can_connect_device === false) return null;
  if (isRemnawaveSubscription(key)) {
    const page = [key.subscription_page_url, key.remnawave_link].map(value => value?.trim() || "").find(isWebUrl);
    return page ? { href: page, target: "_blank" } : null;
  }
  const raw = key.key?.trim() || "";
  if (!isUsableLink(raw)) return null;
  const clientCommand = /^(happ|incy|v2raytun|uxway|dodoapp):\/\//i.test(raw);
  if (!clientCommand && !isWebUrl(raw) && !/^(?:vless|vmess|trojan|ss|ssr):\/\/.+/i.test(raw)) {
    const protocol = /^([a-z][a-z0-9+.-]*:)\/\/.+/i.exec(raw)?.[1].toLowerCase();
    if (!protocol || !SUBSCRIPTION_IMPORT_SCHEMES.includes(protocol)) return null;
    const selected = options.app;
    if (selected && !selected.deepLink.toLowerCase().startsWith(protocol) && selected.id.toLowerCase() + ":" !== protocol) return null;
    return { href: raw, target: "_self" };
  }
  const platform = options.platform ?? initialPlatform(DEFAULT_APP_CATALOG, detectPlatform());
  const platformTemplate = platform === "linux" ? undefined : options.connect?.[platform]?.trim();
  let href = resolveImportUrl(raw, options.app ?? null, platform, platformTemplate ? { [platform]: platformTemplate } : undefined);
  if (!clientCommand && href === raw) {
    const app = options.app
      ? DEFAULT_APP_CATALOG.find(item => item.id === options.app?.id && item.platforms.includes(platform))
      : DEFAULT_APP_CATALOG.find(item => item.platforms.includes(platform));
    if (!app) return null;
    href = resolveImportUrl(raw, app, platform);
  }
  return href ? { href, target: isWebUrl(href) ? "_blank" : "_self" } : null;
}

export function remnawavePageUnavailableText(locale: string): string {
  return locale === "en" ? "The Remnawave subscription page is unavailable." : "Страница подписки Remnawave пока недоступна.";
}

export function remnawavePageOpenErrorText(locale: string): string {
  return locale === "en" ? "Could not open the subscription page." : "Не удалось открыть страницу подписки.";
}
