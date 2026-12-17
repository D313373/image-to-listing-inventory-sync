import { ebayApiBase, ebayJson } from './ebay-sell-revise';
import { dig, type Obj } from './envelope-core';

function record(value: unknown): Obj {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Obj : {};
}

function positive(value: unknown): boolean {
  return typeof value === 'number' && Number.isFinite(value) && value > 0;
}

export function packageIssues(inventory: Obj, calculated: boolean, byWeight: boolean): string[] {
  const pkg = record(inventory.packageWeightAndSize);
  const weight = record(pkg.weight);
  const dims = record(pkg.dimensions);
  const issues: string[] = [];
  if (calculated || byWeight || pkg.weight != null) {
    if (!positive(weight.value)) issues.push('package weight (positive measured value)');
    if (!['OUNCE', 'POUND', 'GRAM', 'KILOGRAM'].includes(String(weight.unit))) issues.push('package weight unit');
  }
  if (calculated || pkg.dimensions != null) {
    for (const axis of ['length', 'width', 'height']) {
      if (!positive(dims[axis])) issues.push(`package ${axis}`);
    }
    if (!['INCH', 'FEET', 'CENTIMETER', 'METER'].includes(String(dims.unit))) issues.push('package dimension unit');
  }
  return issues;
}

async function applicationToken(fetchImpl: typeof fetch): Promise<string> {
  const client = process.env.EBAY_CLIENT_ID?.trim();
  const secret = process.env.EBAY_CLIENT_SECRET?.trim();
  if (!client || !secret) throw new Error('Missing eBay application credentials');
  const response = await fetchImpl(`${ebayApiBase()}/identity/v1/oauth2/token`, {
    method: 'POST', redirect: 'error', signal: AbortSignal.timeout(12000),
    headers: {
      Authorization: `Basic ${Buffer.from(`${client}:${secret}`).toString('base64')}`,
      'Content-Type': 'application/x-www-form-urlencoded',
    },
    body: new URLSearchParams({ grant_type: 'client_credentials', scope: 'https://api.ebay.com/oauth/api_scope' }).toString(),
  });
  if (!response.ok) throw new Error('Taxonomy authentication failed');
  const token = record(await response.json()).access_token;
  if (typeof token !== 'string' || !token.trim()) throw new Error('Missing taxonomy token');
  return token;
}

/** Read-only metadata checks for a new publication. Never infer policy from its name. */
export async function publicationIssues(inventory: Obj, offer: Obj, userToken: string, fetchImpl: typeof fetch): Promise<string[]> {
  const issues: string[] = [];
  const get = async (path: string, token: string): Promise<Obj> => {
    const response = await ebayJson('GET', path, token, undefined, fetchImpl);
    if (response.status !== 200) throw new Error('Metadata lookup failed');
    return record(response.body);
  };
  const policyId = String(dig(offer, ['listingPolicies', 'fulfillmentPolicyId']) ?? '').trim();
  const marketplace = String(offer.marketplaceId ?? '').trim();
  let calculated = false;
  let byWeight = false;
  let check = 'fulfillment policy';
  try {
    if (!/^[a-zA-Z0-9_-]+$/.test(policyId)) throw new Error('Invalid policy ID');
    const policy = await get(`/sell/account/v1/fulfillment_policy/${policyId}`, userToken);
    if (String(policy.fulfillmentPolicyId) !== policyId || policy.marketplaceId !== marketplace) throw new Error('Policy mismatch');
    const options = policy.shippingOptions;
    if (!Array.isArray(options) || !options.length) {
      if (policy.localPickup !== true || (options != null && !Array.isArray(options))) throw new Error('Unknown shipping method');
    } else {
      for (const entry of options) {
        check = 'shipping method';
        const option = record(entry);
        if (option.costType === 'CALCULATED') calculated = true;
        else if (option.costType !== 'FLAT_RATE') throw new Error('Unknown shipping method');
        if (option.rateTableId != null) {
          check = 'shipping rate table';
          const id = String(option.rateTableId);
          if (!/^[a-zA-Z0-9_-]+$/.test(id)) throw new Error('Invalid rate table ID');
          const table = await get(`/sell/account/v2/rate_table/${id}`, userToken);
          if (String(table.rateTableId) !== id || table.marketplaceId !== marketplace) throw new Error('Rate table mismatch');
          if (table.rateTableBasis === 'WEIGHT') byWeight = true;
          else if (!['ITEM', 'SURCHARGE'].includes(String(table.rateTableBasis))) throw new Error('Unknown rate basis');
        }
      }
    }
  } catch {
    issues.push(`could not verify ${check} with eBay`);
  }
  issues.push(...packageIssues(inventory, calculated, byWeight));
  check = 'category service authentication';
  try {
    const appToken = await applicationToken(fetchImpl);
    check = 'marketplace category tree';
    const tree = await get(`/commerce/taxonomy/v1/get_default_category_tree_id?marketplace_id=${encodeURIComponent(marketplace)}`, appToken);
    const treeId = String(tree.categoryTreeId ?? '');
    if (!/^\d+$/.test(treeId)) throw new Error('Invalid tree');
    const supplied = record(dig(inventory, ['product', 'aspects']));
    for (const category of new Set([offer.categoryId, offer.secondaryCategoryId].filter(v => v != null && v !== ''))) {
      check = 'category ID';
      if (!/^\d+$/.test(String(category))) throw new Error('Invalid category');
      check = `required item specifics for category ${category}`;
      const metadata = await get(`/commerce/taxonomy/v1/category_tree/${treeId}/get_item_aspects_for_category?category_id=${category}`, appToken);
      if (!Array.isArray(metadata.aspects)) throw new Error('Missing aspects');
      for (const entry of metadata.aspects) {
        const aspect = record(entry);
        const required = record(aspect.aspectConstraint).aspectRequired;
        if (typeof required !== 'boolean') throw new Error('Unknown aspect requirement');
        if (!required) continue;
        const name = aspect.localizedAspectName;
        if (typeof name !== 'string' || !name.trim()) throw new Error('Missing aspect name');
        const values = Object.hasOwn(supplied, name) ? supplied[name] : undefined;
        if (!Array.isArray(values) || !values.some(v => typeof v === 'string' && v.trim())) {
          issues.push(`item specific ${name} (category ${category})`);
        }
      }
    }
  } catch {
    issues.push(`could not verify ${check} with eBay`);
  }
  return issues;
}

const CONDITION_IDS: Record<string, string> = {
  NEW: '1000', NEW_OTHER: '1500', NEW_WITH_DEFECTS: '1750', CERTIFIED_REFURBISHED: '2000',
  EXCELLENT_REFURBISHED: '2010', VERY_GOOD_REFURBISHED: '2020', GOOD_REFURBISHED: '2030',
  SELLER_REFURBISHED: '2500', LIKE_NEW: '2750', PRE_OWNED_EXCELLENT: '2990', USED_EXCELLENT: '3000',
  PRE_OWNED_FAIR: '3010', USED_VERY_GOOD: '4000', USED_GOOD: '5000', USED_ACCEPTABLE: '6000',
  FOR_PARTS_OR_NOT_WORKING: '7000',
};
const CONDITION_ENUMS: Record<string, string> = Object.fromEntries(Object.entries(CONDITION_IDS).map(([k, v]) => [v, k]));
const USED_FALLBACK = ['3000'];
const CONDITION_FALLBACKS: Record<string, string[]> = {
  '1500': ['3000'], '1750': ['1500', '3000'], '2000': ['2500', '3000'], '2010': ['2500', '3000'],
  '2020': ['2500', '3000'], '2030': ['2500', '3000'], '2500': ['3000'], '2750': USED_FALLBACK,
  '2990': USED_FALLBACK, '3010': USED_FALLBACK, '4000': USED_FALLBACK, '5000': USED_FALLBACK, '6000': USED_FALLBACK,
};

/** Closest condition the category accepts (e.g. USED_GOOD -> USED_EXCELLENT where eBay only offers "Used"); null when none fits. */
export function pickAllowedCondition(condition: string, allowedIds: string[]): string | null {
  const id = CONDITION_IDS[condition] ?? condition;
  for (const candidate of [id, ...(CONDITION_FALLBACKS[id] ?? [])]) {
    if (allowedIds.includes(candidate)) return CONDITION_ENUMS[candidate] ?? candidate;
  }
  return null;
}

/** Condition IDs eBay allows for a category, or null when the lookup fails. */
export async function categoryConditionIds(category: string, marketplace: string, fetchImpl: typeof fetch): Promise<string[] | null> {
  if (!/^\d+$/.test(category) || !/^[A-Z_]+$/.test(marketplace)) return null;
  try {
    const token = await applicationToken(fetchImpl);
    const path = `/sell/metadata/v1/marketplace/${marketplace}/get_item_condition_policies?filter=${encodeURIComponent(`categoryIds:{${category}}`)}`;
    const response = await ebayJson('GET', path, token, undefined, fetchImpl);
    if (response.status !== 200) return null;
    const policy = (record(response.body).itemConditionPolicies as unknown[] | undefined)?.map(record).find(p => String(p.categoryId) === category);
    const ids = Array.isArray(policy?.itemConditions) ? policy.itemConditions.map(c => String(record(c).conditionId ?? '')).filter(Boolean) : [];
    return ids.length ? ids : null;
  } catch {
    return null;
  }
}
