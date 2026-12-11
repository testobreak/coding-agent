import * as vscode from 'vscode';
import * as path from 'path';
import * as fs from 'fs';
import * as os from 'os';
import { AgentClient } from './agentClient';

export class InlineEditManager {
    private static activeProposals = new Map<string, { originalUri: vscode.Uri, tempUri: vscode.Uri, content: string }>();

    /** Show a diff for a SEARCH/REPLACE-style `patch` against the file on disk. */
    public static async showDiffPreview(originalFilePath: string, patch: string) {
        try {
            const originalContent = fs.readFileSync(originalFilePath, 'utf8');
            // Ask the agent to apply the patch in memory (the server refuses to write
            // outside the repository, so it cannot patch a file in the temp dir).
            const proposedContent = await AgentClient.previewPatch(originalContent, patch);
            await this.showProposal(originalFilePath, proposedContent);
        } catch (e) {
            vscode.window.showErrorMessage(`Failed to generate diff preview: ${e}`);
        }
    }

    /** Show a diff between the file and the agent's full proposed content, with Accept/Reject. */
    public static async showProposal(originalFilePath: string, proposedContent: string) {
        const originalUri = vscode.Uri.file(originalFilePath);

        try {
            // Create a temp file to hold the proposed content
            const tempDir = os.tmpdir();
            const ext = path.extname(originalFilePath);
            const tempFilePath = path.join(tempDir, `agent_proposal_${Date.now()}${ext}`);
            const tempUri = vscode.Uri.file(tempFilePath);
            fs.writeFileSync(tempFilePath, proposedContent, 'utf8');
            
            // Store active proposal
            this.activeProposals.set(originalFilePath, {
                originalUri,
                tempUri,
                content: proposedContent
            });

            // Open native VS Code diff comparison
            await vscode.commands.executeCommand(
                'vscode.diff',
                originalUri,
                tempUri,
                `Agent Proposed Changes: ${path.basename(originalFilePath)}`
            );

            // Show options to Accept or Reject
            vscode.window.showInformationMessage(
                `Agent proposed changes. Do you want to accept or reject them?`,
                'Accept', 'Reject'
            ).then(selection => {
                if (selection === 'Accept') {
                    this.acceptProposal(originalFilePath);
                } else if (selection === 'Reject') {
                    this.rejectProposal(originalFilePath);
                }
            });

        } catch (e) {
            vscode.window.showErrorMessage(`Failed to generate diff preview: ${e}`);
        }
    }

    public static async acceptProposal(originalFilePath: string) {
        const proposal = this.activeProposals.get(originalFilePath);
        if (!proposal) {
            vscode.window.showWarningMessage(`No active proposal found for ${originalFilePath}`);
            return;
        }

        try {
            // Apply through the editor rather than writing the file underneath it, so
            // an open (possibly unsaved) document is updated in place, undoable, and
            // never conflicts with "file changed on disk".
            const doc = await vscode.workspace.openTextDocument(proposal.originalUri);
            const fullRange = new vscode.Range(doc.positionAt(0), doc.positionAt(doc.getText().length));
            const edit = new vscode.WorkspaceEdit();
            edit.replace(proposal.originalUri, fullRange, proposal.content);
            if (!(await vscode.workspace.applyEdit(edit))) {
                throw new Error('the editor rejected the edit');
            }
            await doc.save();
            vscode.window.showInformationMessage(`Successfully applied changes to ${path.basename(originalFilePath)}`);
            this.cleanup(originalFilePath, proposal.tempUri);
        } catch (e) {
            vscode.window.showErrorMessage(`Failed to apply changes: ${e}`);
        }
    }

    public static rejectProposal(originalFilePath: string) {
        const proposal = this.activeProposals.get(originalFilePath);
        if (!proposal) {
            return;
        }
        vscode.window.showInformationMessage(`Discarded changes for ${path.basename(originalFilePath)}`);
        this.cleanup(originalFilePath, proposal.tempUri);
    }

    private static cleanup(filePath: string, tempUri: vscode.Uri) {
        this.activeProposals.delete(filePath);
        try {
            if (fs.existsSync(tempUri.fsPath)) {
                fs.unlinkSync(tempUri.fsPath);
            }
        } catch (e) {}
        
        // Close the active diff tab
        vscode.commands.executeCommand('workbench.action.closeActiveEditor');
    }
}
