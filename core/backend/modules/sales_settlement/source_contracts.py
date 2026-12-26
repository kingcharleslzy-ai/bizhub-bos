"""Channel-independent customer statement observation contract."""
from backend.modules.platform.agent_runtime.public import record_spec
from dataclasses import replace


def customer_statement_spec(*, agents, owner_schema_enricher=None):
    from .statement_reconciliation import read_customer_statement_context

    def enrich(spec, schema):
        if owner_schema_enricher is not None:
            schema = owner_schema_enricher(spec, schema)
        schema["properties"]["owner_context"] = {"type": "object"}
        return schema

    spec = record_spec(
        'customer_statement',
        agents=agents,
        facts={'type': 'object',
         'additionalProperties': False,
         'properties': {'message_date': {'type': ['string', 'null']},
                        'subject': {'type': ['string', 'null']},
                        'sender': {'type': ['string', 'null']},
                        'summary': {'type': ['string', 'null']},
                        'requires_reply': {'type': ['boolean', 'null']},
                        'attachment_refs': {'type': 'array', 'items': {'type': 'string'}},
                        'notes': {'type': ['string', 'null']}},
         'required': ['message_date',
                      'subject',
                      'sender',
                      'summary',
                      'requires_reply',
                      'attachment_refs',
                      'notes']},
        identity=('message_date', 'subject'),
        owner_schema_enricher=enrich,
        owner_case_context_reader=read_customer_statement_context,
        compiler='mail_context',
        owner=None,
        effect='context',
        description='客户对账单和月度台账：只用来核对已有订单和未结清状态；里面的历史发货、货款、收款行不是新交易，不逐行入账，空值不当零。'
                    '群里发的对账单就算数，只有截图、没有原表时照图核：先比总数量和总金额，总数对得上就写进 notes，不用 review；'
                    '总数对不上才逐行找差在哪，差额能用账上已提交的单据说清的（对方笔误、日期差几天）也写进 notes；'
                    '以前办结的待办只有结论里写明了这一笔（同一天、同样的差额）才算核清，核的是更早一版、别的差额，或只写了忽略、不补差额的，都不算；'
                    '其余差额一律用 review，不改记成参考资料，问题里写明哪一天哪一行、表上多少、账上多少。图上看不清的只问看不清的那一处，写明在哪一行哪一栏。',
    )
    return replace(spec, review_risks=(*spec.review_risks, 'formal_relation_ambiguous', 'owner_lifecycle_conflict'))
