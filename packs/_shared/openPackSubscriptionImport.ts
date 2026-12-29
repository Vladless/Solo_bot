import { openSubscriptionImportLink } from "@/lib/telegram-webapp";
import { isRemnawaveSubscription, remnawavePageOpenErrorText, remnawavePageUnavailableText, resolveSubscriptionConnect, type ConnectOptions, type SubscriptionConnectKey } from "./subscriptionDestination";

export function openPackSubscription(key: SubscriptionConnectKey | null | undefined, options: ConnectOptions, locale: string) {
  if (!key || key.actions?.can_connect_device === false) return;
  const destination = resolveSubscriptionConnect(key, options);
  if (!destination && isRemnawaveSubscription(key)) {
    window.alert(remnawavePageUnavailableText(locale));
    return;
  }
  openPackSubscriptionImport(destination?.href ?? "", locale, destination?.target, isRemnawaveSubscription(key));
}

export function openPackSubscriptionImport(url: string, locale: string, target: "_self" | "_blank" = "_self", remnawave = false) {
  if (!url) {
    window.alert(locale === "en"
      ? "Select the app this subscription link was issued for."
      : "Выберите приложение, для которого выдана ссылка на подписку.");
    return;
  }
  if (!openSubscriptionImportLink(url, target)) {
    if (remnawave) {
      window.alert(remnawavePageOpenErrorText(locale));
      return;
    }
    window.alert(locale === "en"
      ? "Could not open the app. Copy your subscription link and add it to your VPN client."
      : "Не удалось открыть приложение. Скопируйте ссылку на подписку и добавьте её в VPN-клиент.");
  }
}
