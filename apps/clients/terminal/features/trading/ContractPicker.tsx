import {
  ContractPicker as SharedContractPicker,
  type ContractOption,
} from "../../src/ui/ContractPicker";
import { t } from "./live-shared";

export type { ContractOption };

export function ContractPicker(props: {
  ariaLabel: string;
  label?: string;
  options: readonly ContractOption[];
  disabled?: boolean;
  maxReached?: boolean;
  onAdd: (id: string) => void;
}) {
  return (
    <SharedContractPicker
      {...props}
      placeholder={t("输入代码或中文品种名，如 SHFE.rb / 螺纹钢")}
      emptyLabel={t("未找到匹配品种或合约")}
      addLabel={t("添加")}
    />
  );
}
