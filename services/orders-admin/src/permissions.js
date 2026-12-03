// Hangi rol hangi işlemi yapabilir? Güvenlik kararları LLM'e değil, bu tabloya bağlıdır.
export const PERMISSIONS = {
  'product.create': ['owner', 'manager', 'editor'],
  'product.price': ['owner', 'manager', 'editor'],
  'product.price_bulk': ['owner', 'manager'],
  'stock.adjust': ['owner', 'manager', 'editor'],
  'order.create': ['owner', 'manager', 'editor', 'customer'],
  'order.cancel': ['owner', 'manager', 'editor'],
  'refund.small': ['owner', 'manager', 'editor'],
  'refund.large': ['owner', 'manager'],
  'user.manage': ['owner'],
  'read': ['owner', 'manager', 'editor', 'viewer'],
};

// Bu tutarın üstündeki iadeyi sadece yönetici/sahip yapabilir (kuruş).
export const REFUND_EDITOR_LIMIT_CENTS = 100000; // 1.000 TL

export function can(role, action) {
  return (PERMISSIONS[action] ?? []).includes(role);
}

export function refundAction(amountCents) {
  return amountCents > REFUND_EDITOR_LIMIT_CENTS ? 'refund.large' : 'refund.small';
}
