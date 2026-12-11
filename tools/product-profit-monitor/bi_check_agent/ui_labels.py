"""Display labels for the existing rules and business fields."""
from bi_check_agent.rule_catalog import RULES

RULE_LABELS_EN = {key: rule.label_en for key, rule in RULES.items()}
RULE_LABELS_EN.update({
    'zero_units_with_sales': 'Units = 0 AND Sales ≠ 0',
    'zero_sales_with_units': 'Sales = 0 AND Units ≠ 0',
    'missing_product_cost': 'Base Product Cost IS NULL OR ≤ 0',
    'unit_cost_non_positive': 'Unit Cost ≤ 0',
    'outbound_match': 'Outbound Line Match',
    'source_integrity': 'Source Data Integrity',
})

FIELD_LABELS = {
    'marketplace': 'Marketplace', 'market_place': 'Marketplace', 'store': 'Store',
    'sku': 'SKU', 'ir': 'IR', 'main_ir': 'Main IR', 'order_id': 'Order ID',
    'follower': 'Owner', 'brand': 'Brand', 'category': 'Category',
    'category_exclude': 'Exclude Category', 'ir_exclude': 'Exclude IR',
    'attribute_use_for': 'Use For', 'attribute_screen_size': 'Screen Size',
    'attribute_touch': 'Touchscreen', 'attribute_processor_series': 'Processor Series',
    'has_product_cost': 'Has Product Cost', 'has_sale_price': 'Has Sale Price',
    'day': 'Day', 'week': 'Week', 'month': 'Month',
    '规则命中样本数': 'Matches', '来源记录数': 'Source Rows', 'anomaly_rules': 'Rule',
}

PROFIT_ITEMS = {
    '销售额': 'Gross Sales', '促销': 'Promotion', '产品与改装成本': 'Product & Hardware Cost',
    '佣金': 'Commission', '广告': 'Ad Spend', '运费': 'Shipping Fee',
}
