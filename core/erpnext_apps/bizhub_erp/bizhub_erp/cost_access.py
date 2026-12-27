"""看不到成本栏的人，换个接口也要不到成本。

为什么在账本里拦：以前拦在网关、按网址认，把命令夹在别的地址里就绕过去了（#4795）。官方不管从哪条路来（两版接口、
cmd、搜索框、外面的 AI），都先认 hooks 里 override_whitelisted_methods 登记的这几个。
谁能看只有一个说法：货品的“估价”栏他看不看得到（官方字段级别），不另立名单。
只拦一样货的成本单价，数量、成交价照给；按货品组汇总的金额、图表不在这里。
"""

from functools import wraps

import frappe
from erpnext.stock import get_item_details as pricing
from erpnext.stock import utils
from erpnext.stock.doctype.quick_stock_balance import quick_stock_balance
from frappe.desk.form import load, save

_COST = {"valuation_rate", "last_purchase_rate", "gross_profit", "value"}


def _hidden():
	item = frappe.get_meta("Item")
	return item.get_field("valuation_rate").permlevel not in (0, *item.get_permlevel_access())


def _without_cost(official):
	@frappe.whitelist()
	@wraps(official)
	def answer(*args, **kwargs):
		found = official(*args, **kwargs)
		if not _hidden():
			return found
		if isinstance(found, dict):
			return {key: value for key, value in found.items() if key not in _COST}
		frappe.throw("你的岗位看不到成本。", frappe.PermissionError)

	return answer


def _without_history(official):
	"""打开、存单子时官方一并带回修改记录原文，不认字段级别：改一次订单数量，毛利前后的数就在里面。
	页面显示的时间线是另一个口，官方已经按级别挡了，所以这里整份不带。官方下一个大版也挡了，升上去就撤。"""
	@frappe.whitelist(methods=frappe.allowed_http_methods_for_whitelisted_func[official])
	@wraps(official)
	def answer(*args, **kwargs):
		found = official(*args, **kwargs)
		if frappe.response.get("docinfo") and _hidden():
			frappe.response["docinfo"]["versions"] = []
		return found

	return answer


getdoc = _without_history(load.getdoc)
get_docinfo = _without_history(load.get_docinfo)
savedocs = _without_history(save.savedocs)
cancel = _without_history(save.cancel)
discard = _without_history(save.discard)
get_item_details = _without_cost(pricing.get_item_details)
get_valuation_rate = _without_cost(pricing.get_valuation_rate)
get_incoming_rate = _without_cost(utils.get_incoming_rate)
get_stock_item_details = _without_cost(quick_stock_balance.get_stock_item_details)


@frappe.whitelist()
@wraps(utils.get_stock_balance)
def get_stock_balance(*args, **kwargs):
	if _hidden():
		kwargs["with_valuation_rate"] = False
	return utils.get_stock_balance(*args, **kwargs)
