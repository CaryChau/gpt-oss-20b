## PHP function Module
- Production -> Production Worksheet
- All following functions are from this module
- use `read` tool to browser the target php file

## Data source in phpMyAdmin
- records in table 'psht_mas' in database redesign
- table structure refer to psht_mas.md

## Tools in this module
- systemfunction refer to common/system_function.php

### Linked php functions
- prod_main.php: ` path: pro/prod_main.php `
- prod_get.php ` path: pro/prod_get.php `

#### Analysis Sample
1. find the program that directly represent the final result.
```php
    // pws record turn red in pro/prod_main.php
    if ($wsm_row['status'] == 1)
        echo "<a href='prod_mas.php?action=modify&id=" . $wsm_row['wsm_id'] . "' style='color:red;'>";
    else
        echo "<a href='prod_mas.php?action=modify&id=" . $wsm_row['wsm_id'] . "'>";
```
2. find the program that indirectly lead to the final result.
```php
    // btnCheck2 update the field 'status' of ws record in pro/prod_mas.php
    <tr>
        <td>Checked by <?= $cocode ?>: &nbsp; </td>
        <td><?php
        
            if ($wsm_checkby2 == NULL){
                $sql = "SELECT * From `worksheet_send_list` where `wsl_ws_id` = {$_REQUEST['id']} AND `wsl_status` = 0";
                $data = mysql_query($sql);
                if ($row = mysql_fetch_array($data)) {
                    $wsm_checkby2 = $row['wsl_check_by'];
                    $wsm_checkdate2 = $row['wsl_date'];
                }
            }
        
            if (($_SESSION['login']['level'] >= $wsm_step || $level3a) && $wsm_checkby2 == NULL && $_SESSION['login']['level'] >= 2.9) {
            ?>
                <input type="submit" name="btnCheck2" value="Confirmed" style="width:100px;" <?= $_REQUEST['action'] == "add" ? "disabled" : "" ?>>
            <?php
            } else {
                echo $wsm_checkby2 . "&nbsp;&nbsp;&nbsp;&nbsp;" . $wsm_checkdate2;
            }
            ?>
        </td>
    </tr>
```
3. find the program that how many fields updated after btnCheck2 clicked
```php
    // result of btnCheck2 in pro/prod_get.php
    if (isset($_POST['btnCheck2'])) {
        include_once '../common/systemfunction.php';
        $systemfunction = new Systemfunction();
        $approval_cut_off_time = $systemfunction->getConfig('ws_approve_time_cut_off');
        $time = date("Y/m/d H:i:s");
        if (date("H:i:s") < $approval_cut_off_time) {
            mysql_query("UPDATE `psht_mas` SET 
                                `wsm_checkby2` = '$_SESSION[username]',
                                `wsm_checkdate2` = '$time',
                                `status` = '1',
                                `wsm_stage` = 'WIP', 
                                `wsm_stagedate` = '" . date("Y-m-d") . "',
                                `wsm_step` = '4'
                            WHERE `wsm_id` = $_REQUEST[id] ");
            echo '<script language = "JavaScript">window.location="prod_mas.php?action=modify&id=' . $_REQUEST['id'] . '";</script>';
        } else {
            $checked = $systemfunction->checkWSSendList($_REQUEST['id']);
            if ($checked) {
                echo '<script language = "JavaScript">alert("This W/S# already checked, system will approve and send it at next day 01:00 AM");</script>';
            } else {
                $insert['wsl_ws_id'] = $_REQUEST['id'];
                $insert['wsl_wsno'] = $_POST['wsm_wsno'];
                $insert['wsl_date'] = $time;
                $insert['wsl_check_by'] = $_SESSION['username'];
                $insert['wsl_status'] = '0';
                $systemfunction->insertWSSendList($insert);
                echo '<script language = "JavaScript">alert("This W/S# will approve and send at next day 01:00 AM");</script>';
            }
        }
        echo '<script language = "JavaScript">window.location="prod_mas.php?action=modify&id=' . $_REQUEST['id'] . '";</script>';
    }

```

# Output rules for this module
- The "JSON only" rule in the PHP analysis instructions applies only when asked to analyze a single file.
- For troubleshooting requests, follow the Analysis Sample: read the programs
  with `read`, then answer with:
  1. Root cause, with file:line evidence for each program involved
  2. Tables and fields involved (read psht_mas.md for the structure)
  3. Proposed SQL, one UPDATE per affected record. Use SQL date functions
     (e.g. CURDATE()), never PHP expressions.
- Never run SQL. Only propose it.